"""One program gives the same files, whatever folder holds its source, its output or the shell."""
from contextlib import chdir
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.frontend.modules import compile_path
from tests.test_stable_c_names import PROGRAM, write

LIBRARY = {'lib.crk': 'import part.{twice}\nexport extern "C" fn four(n: i32) -> i32 { return twice(twice(n)) }\n',
           'part.crk': 'pub fn twice(n: i32) -> i32 { return n + n }\n'}
# The names change the order of the source paths: "a" sorts before the shipped modules, "zz" after them.
FOLDERS = ("a", "zz/second and longer")


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class ReproducibleBuilds(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def build(self, source, output, shell, *, path="", **options):
        """The files of one build, started in the folder shell with one more folder on PATH."""
        shell.mkdir(parents=True, exist_ok=True)
        with chdir(shell), patch.dict(os.environ, {"PATH": os.environ["PATH"] + path}):
            _, checker, diagnostics, _ = compile_path(source)
            self.assertEqual(diagnostics, [])
            build(checker, output, **options)
        return {name: (output / name).read_bytes()
                for name in ("program", "module.so", "module.wasm", "module.o", "libmodule.a", "module.c")
                if (output / name).exists()}

    def both(self, files, entry, **options):
        """The files of two builds that share nothing but the text of the source."""
        found = []
        for index, name in enumerate(FOLDERS):
            folder = self.root / name
            write(folder / "source", files)
            found.append(self.build(folder / "source" / entry, folder / "out", folder / "shell",
                                    path=f":/unused/{index}", **options))
        self.assertEqual(*map(sorted, found))
        return found

    def assert_same(self, expected, files, entry, **options):
        first, second = self.both(files, entry, **options)
        self.assertEqual(sorted(first), sorted([*expected, "module.c"]))
        for name in first:
            self.assertEqual(first[name], second[name], name + " depends on a folder")
            self.assertNotIn(str(self.root).encode(), first[name])

    def test_one_unit(self):
        self.assert_same(["program", "module.so"], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="none", native_artifact="both")

    @unittest.skipUnless(shutil.which("ld.lld"), "ld.lld required")
    def test_thin_lto(self):
        self.assert_same(["program", "module.so"], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="thin", native_artifact="both")

    @unittest.skipUnless(shutil.which("ld.lld"), "ld.lld required")
    def test_full_lto(self):
        self.assert_same(["program"], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="full", native_artifact="exe")

    def test_clang_wasm(self):
        self.assert_same(["module.wasm"], PROGRAM, "app/main.crk", target="wasm", optimize=True)

    def test_clang_wasm_with_a_memory_limit(self):
        self.assert_same(["module.wasm"], PROGRAM, "app/main.crk", target="wasm", optimize=True, memory_limit=64 << 20)

    def test_libraries(self):
        for expected, options in (("libmodule.a", {"optimize": True, "native_artifact": "static"}),
                                  ("module.o", {"profile": "freestanding"})):
            with self.subTest(expected):
                self.assert_same([expected], LIBRARY, "lib.crk", target="native", **options)
                for name in FOLDERS: shutil.rmtree(self.root / name)

    def test_units_without_reports(self):
        # Several units at -O0. A build that reports traps names the source, see below.
        self.assert_same(["program", "module.so"], PROGRAM, "app/main.crk", target="native",
                         native_artifact="both", trap_reports=False)

    def test_debug_files_name_the_source_folder_only(self):
        # Trap reports hold the path of the source, so that people and debuggers find it.
        write(self.root / "source", PROGRAM)
        found = [self.build(self.root / "source/app/main.crk", self.root / name / "out", self.root / name / "shell",
                            target="both", native_artifact="both") for name in FOLDERS]
        self.assertEqual(sorted(found[0]), ["module.c", "module.so", "module.wasm", "program"])
        for name, data in found[0].items():
            self.assertEqual(data, found[1][name], name + " depends on the output or the working folder")
            self.assertIn(str(self.root / "source/app/main.crk").encode(), data)
            self.assertNotIn(str(self.root / "a").encode(), data)

    def test_another_working_folder_reuses_every_object(self):
        write(self.root, PROGRAM)
        options = {"target": "both", "optimize": True, "native_lto": "none", "native_artifact": "exe"}
        self.build(self.root / "app/main.crk", self.root / "out", self.root / "one", **options)
        real, commands = subprocess.run, []
        def record(command, *args, **kwargs):
            commands.append(command)
            return real(command, *args, **kwargs)
        with patch("crank_lang.backends.c.native_build.run", record), patch("subprocess.run", record):
            self.build(self.root / "app/main.crk", self.root / "out", self.root / "two", **options)
        self.assertTrue(commands)
        self.assertEqual([command for command in commands if "-o" in command], [])


if __name__ == "__main__":
    unittest.main()
