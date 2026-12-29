"""Linux system input diagnostics without invoking a compiler or linker."""
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.frontend.c_inputs import Library, read_inputs
from crank_lang.frontend.frontend import Fault

SQLITE = Path(__file__).resolve().parents[1] / "libraries/sqlite"


class LinuxInputs(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(native_build, "host_target", return_value=native_build.ELF))
        self.driver = self.enterContext(patch.object(native_build, "run"))
        self.sqlite = Library("sqlite", str(SQLITE), read_inputs(SQLITE), SimpleNamespace(made_at=None))

    def refusal(self, watched=None):
        with self.assertRaises(Fault) as caught:
            native_build.c_input_systems([self.sqlite], "clang", watched)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E824")
        self.assertIs(diagnostic.token, self.sqlite.token)
        self.assertIn("sqlite wants libsqlite3.so.0", diagnostic.message)
        return diagnostic

    def test_driver_failure_names_the_query_at_the_import(self):
        for error in (CalledProcessError(1, ["clang"]), TimeoutExpired(["clang"], 60)):
            with self.subTest(error=error):
                self.driver.side_effect = error
                diagnostic = self.refusal()
                self.assertIn("libsqlite3.so", diagnostic.message)
                self.assertIn("-print-file-name=libsqlite3.so", diagnostic.hint)

    def test_selected_file_can_disappear_or_be_unreadable(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "SDK folder" / "libsqlite3.so"
        self.driver.return_value.stdout = str(path) + "\n"
        for directory in (False, True):
            with self.subTest(directory=directory):
                if directory:
                    path.mkdir(parents=True)
                watched = {}
                diagnostic = self.refusal(watched)
                self.assertIn(str(path), diagnostic.message)
                self.assertEqual(watched, {"libsqlite3.so": path})

    def test_missing_package_keeps_the_install_hint(self):
        self.driver.return_value.stdout = "libsqlite3.so\n"
        self.assertIn("libsqlite3-dev", self.refusal().hint)
