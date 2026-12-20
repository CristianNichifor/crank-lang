"""macOS system libraries use the exact SDK stubs in the receipt."""
import os
import shutil
import subprocess
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build


class MacOSLibraryTests(unittest.TestCase):
    def test_explicit_sdk_records_the_stub_and_detects_replacement(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"SDKROOT": folder}), \
                patch.object(native_build, "host_target", return_value=native_build.MACHO):
            stub = Path(folder) / "usr/lib/libSystem.tbd"
            with self.assertRaisesRegex(ValueError, "missing macOS SDK stub"):
                native_build.link_library_inputs(["c"], "clang")
            stub.parent.mkdir(parents=True)
            stub.write_bytes(b"first")
            inputs = native_build.link_library_inputs(["c"], "clang")
            self.assertEqual(inputs[0]["path"], str(stub))
            native_build.verify_foreign_inputs(inputs)
            stub.write_bytes(b"second")
            with self.assertRaisesRegex(ValueError, "changed during build"):
                native_build.verify_foreign_inputs(inputs)

    def test_one_sdk_supplies_ordered_repeated_stubs(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"SDKROOT": "/"}), \
                patch.object(native_build, "host_target", return_value=native_build.MACHO), \
                patch.object(native_build, "run") as query:
            sdk = Path(folder) / "Developer Kit, SDK"
            lib = sdk / "usr/lib"
            lib.mkdir(parents=True)
            system, z = lib / "libSystem.tbd", lib / "libz.tbd"
            system.write_bytes(b"system")
            z.write_bytes(b"zlib")
            query.return_value = CompletedProcess([], 0, stdout=str(sdk) + "\n")
            inputs = native_build.link_library_inputs(["z", "c", "z"], "clang")
            query.assert_called_once()
            self.assertEqual([item["name"] for item in inputs], ["z", "c", "z"])
            self.assertEqual([item["path"] for item in inputs], list(map(str, (z, system, z))))
            self.assertEqual(native_build.MACHO.library_options(inputs), list(map(str, (z, system, z))))
            native_build.verify_foreign_inputs(inputs)
            z.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed during build"):
                native_build.verify_foreign_inputs(inputs)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("ld64.lld"), "Mach-O cross-linker required")
    def test_dylib_uses_the_install_name_from_the_recorded_stub(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"SDKROOT": folder}), \
                patch.object(native_build, "host_target", return_value=native_build.MACHO):
            stub = Path(folder) / "usr/lib/libfixture.tbd"
            stub.parent.mkdir(parents=True)
            stub.write_text("""--- !tapi-tbd
tbd-version: 4
targets: [ arm64-macos ]
install-name: '/usr/lib/libfixture.1.dylib'
exports:
  - targets: [ arm64-macos ]
    symbols: [ _fixture_version ]
...
""")
            inputs = native_build.link_library_inputs(["fixture"], "clang")
            dest = Path(folder) / "module.so"
            subprocess.run(["clang", "--target=arm64-apple-macos11", "-dynamiclib", "-nostdlib",
                            "-fuse-ld=lld", "-Wl,-undefined,error", *native_build.MACHO.library_options(inputs),
                            "-x", "c", "-", "-o", dest], text=True, timeout=60, check=True,
                           input="extern int fixture_version; int version(void) { return fixture_version; }")
            self.assertIn(b"/usr/lib/libfixture.1.dylib\0", dest.read_bytes())
            self.assertNotIn(os.fsencode(stub), dest.read_bytes())

    def test_xcrun_failure_or_relative_sysroot_is_an_sdk_error(self):
        with patch.dict(os.environ, {"SDKROOT": "relative"}), patch.object(native_build, "run") as query:
            with self.assertRaisesRegex(ValueError, "absolute macOS SDK path"):
                native_build.macos_sdk()
            query.assert_not_called()
            os.environ["SDKROOT"] = ""
            for error in (FileNotFoundError("xcrun"), TimeoutExpired("xcrun", 60)):
                query.side_effect = error
                with self.assertRaisesRegex(ValueError, "cannot locate macOS SDK using xcrun"):
                    native_build.macos_sdk()

    def test_default_sdk_comes_from_xcrun(self):
        with patch.dict(os.environ, {"SDKROOT": ""}), patch.object(native_build, "run") as query:
            query.return_value = CompletedProcess([], 0, stdout=str(Path.cwd() / "Developer Kit/MacOSX.sdk") + "\n")
            self.assertEqual(native_build.macos_sdk(), Path.cwd() / "Developer Kit/MacOSX.sdk")
            self.assertEqual(query.call_args.args[0], ["xcrun", "--sdk", "macosx", "--show-sdk-path"])
            query.return_value = CompletedProcess([], 1, stderr="no developer tools")
            with self.assertRaisesRegex(ValueError, "no developer tools"):
                native_build.macos_sdk()


if __name__ == "__main__":
    unittest.main()
