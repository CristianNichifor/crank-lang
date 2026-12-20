"""macOS libc linking uses the SDK's exact libSystem stub."""
import os
from pathlib import Path
from subprocess import CompletedProcess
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
