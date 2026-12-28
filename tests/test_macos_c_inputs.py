"""Portable checks of the SDK input used by the two native SQLite apps."""

from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.frontend.c_inputs import File, Library, read_inputs
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.lockfile import bytes_digest, read_lock

ROOT = Path(__file__).resolve().parents[1]
SQLITE = ROOT / "libraries/sqlite"
STUB = b"""--- !tapi-tbd
tbd-version: 4
targets: [ arm64-macos, x86_64-macos ]
install-name: '/usr/lib/libsqlite3.dylib'
...
"""


class MacOSInputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        sdk = Path(temp.name) / "Developer Kit" / "MacOSX.sdk"
        self.stub = sdk / "usr/lib/libsqlite3.tbd"
        self.stub.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"SDKROOT": str(sdk)}))
        self.enterContext(patch.object(native_build, "host_target", return_value=native_build.MACHO))
        self.sqlite = Library("sqlite", str(SQLITE), read_inputs(SQLITE), None)

    def test_both_apps_pin_the_multi_host_collection(self):
        system, = self.sqlite.inputs.systems
        self.assertEqual(set(system.soname), {"libsqlite3.so.0", "libsqlite3.dylib", "winsqlite3.dll"})
        for app in ("sqlite_store", "doc_site/index"):
            locked = read_lock(ROOT / "applications" / app / "crank.lock")["sqlite"]
            self.assertEqual(locked["files"]["api.crk"], bytes_digest((SQLITE / "api.crk").read_bytes()))
            self.assertEqual(locked["inputs"]["c-inputs.toml"], bytes_digest((SQLITE / "c-inputs.toml").read_bytes()))

    def test_macos_only_admits_system_inputs(self):
        obj = File("lib/fixture.o", "x86_64-linux", "1.0", "MIT")
        mixed = replace(self.sqlite, inputs=replace(self.sqlite.inputs, files=(obj,)))
        with patch("sys.platform", "darwin"):
            for cpu, target in (("x86_64", "x86_64-macos"), ("arm64", "aarch64-macos"), ("other", None)):
                with patch("platform.machine", return_value=cpu):
                    self.assertEqual(native_build.c_input_target([self.sqlite]), target)
                    self.assertIsNone(native_build.c_input_target([self.sqlite, mixed]))

    def test_stub_format_and_main_install_name(self):
        parse = native_build.macos_stub_soname
        embedded = b"--- !tapi-tbd-v3\ninstall-name: /usr/lib/libother.1.dylib\n...\n"
        self.assertEqual(parse(embedded), "libother.1.dylib")
        self.assertEqual(parse(STUB + embedded), "libsqlite3.dylib")
        names = [{"name": "/usr/lib/libsqlite3.dylib"}]
        doc = {"tapi_tbd_version": 5, "main_library": {"install_names": names}}
        self.assertEqual(parse(json.dumps(doc).encode()), "libsqlite3.dylib")
        names.append({"name": "/usr/lib/libsqlite3.1.dylib"})
        self.assertIsNone(parse(json.dumps(doc).encode()))

    def test_sdk_receipt_is_the_linked_file_for_both_owners(self):
        self.stub.write_bytes(STUB)
        other = replace(self.sqlite, name="second")
        with patch.object(native_build, "run") as query:
            inputs = native_build.c_input_systems([self.sqlite, other], "clang")
            query.assert_not_called()
        record, = inputs
        self.assertEqual(record["soname"], "libsqlite3.dylib")
        self.assertEqual(record["sha256"], sha256(STUB).hexdigest())
        self.assertEqual([owner["library"] for owner in record["libraries"]], ["sqlite", "second"])
        self.assertEqual(native_build.MACHO.library_options(inputs), [str(self.stub)])
        native_build.verify_foreign_inputs(inputs)
        self.stub.write_bytes(STUB + b"\n")
        with self.assertRaisesRegex(ValueError, "changed during build"):
            native_build.verify_foreign_inputs(inputs)

    def test_missing_sdk_library_directory_names_the_requested_stub(self):
        self.stub.parent.rmdir()
        with self.assertRaises(Fault) as caught:
            native_build.c_input_systems([self.sqlite], "clang")
        self.assertIn("libsqlite3.tbd", caught.exception.diagnostic.message)

    def test_missing_and_incompatible_sdk_stubs_are_build_errors(self):
        for data in (None, b"unreadable as a stub", STUB.replace(b".dylib", b".1.dylib")):
            with self.subTest(data=data):
                if data is not None:
                    self.stub.write_bytes(data)
                with self.assertRaises(Fault) as caught:
                    native_build.c_input_systems([self.sqlite], "clang")
                error = caught.exception.diagnostic
                self.assertEqual(error.code, "E824")
                self.assertIn("libsqlite3.tbd", error.message)
                self.assertIn("libsqlite3.dylib", error.message)
