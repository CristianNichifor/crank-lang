"""An ordinary build links again when a library or script that the linker read has changed."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.backends.c.backend import build
from crank_lang.frontend.modules import compile_path

AGE = 0.05
SECTION = "SECTIONS {{ .crank_test : {{ LONG({}) KEEP(*(.crank_test)) }} }} INSERT AFTER .data;\n"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "Clang on Linux required")
class LinkInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output, self.source = self.root / "out", self.root / "main.crk"
        self.source.write_text("fn main() -> i32 { return 0 }\n")
        self.folder = self.root / "libraries"
        self.folder.mkdir()
        (self.root / "tools").mkdir()
        path = f"{self.root / 'tools'}{os.pathsep}{os.environ['PATH']}"
        for change in (patch.object(native_build, "LINK_MARGIN", AGE), patch.dict(os.environ, {"PATH": path})):
            change.start()
            self.addCleanup(change.stop)

    def wrap(self, *words, real=shutil.which("clang")):
        """A compiler that passes more options to the linker."""
        path = self.root / "tools" / "clang"
        path.write_text(f'#!/bin/sh\nexec "{real}" -Wno-unused-command-line-argument {" ".join(words)} "$@"\n')
        path.chmod(0o755)

    def library(self, value, path=None):
        """An archive with one number in it."""
        source, unit = self.root / "number.c", self.root / "number.o"
        source.write_text(f"__attribute__((used)) int crank_number = {value}; int crank_get(void) {{ return crank_number; }}\n")
        subprocess.run(["clang", "-fPIC", "-c", str(source), "-o", str(unit)], check=True)
        path = path or self.folder / "libnumber.a"
        path.unlink(missing_ok=True)
        subprocess.run(["ar", "rcsD", str(path), str(unit)], check=True)

    def build(self, target="native", output=None, **options):
        """({file: bytes}, {file: when it was made}) of the linked files."""
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        output = output or self.output
        build(checker, output, target, **options)
        files = [output / name for name in ("program", "module.so", "module.wasm") if (output / name).exists()]
        return {file.name: file.read_bytes() for file in files}, {file.name: file.stat().st_mtime_ns for file in files}

    def assert_reused(self, **options):
        time.sleep(2 * AGE)
        self.build(**options)
        self.assertEqual(self.build(**options)[1], self.build(**options)[1])

    def assert_changes(self, change, reused=True, **options):
        """After change the next build into the same folder is what a build into a new one is."""
        if reused: self.assert_reused(**options)
        before = self.build(**options)[0]
        change()
        found = self.build(**options)[0]
        clean = self.root / "clean"
        shutil.rmtree(clean, ignore_errors=True)
        self.assertNotEqual(found, before)
        self.assertEqual(found, self.build(output=clean, **options)[0])

    def modes(self):
        """A debug build, and a release build where LLD links it."""
        return [{}, *([{"optimize": True, "native_lto": "thin"}] if shutil.which("ld.lld") else [])]

    def test_an_unchanged_build_keeps_its_links(self):
        for options in self.modes():
            with self.subTest(options): self.assert_reused(**options)
        receipt = json.loads((self.output / ".native-cache" / "link-program.json").read_text())
        self.assertTrue(any(Path(path).name.startswith("libc.so") for path in receipt["inputs"]["files"]))
        self.assertEqual(list(self.output.rglob("link-*.d")), [])

    def test_a_linker_script_is_an_input(self):
        script = self.root / "extra.ld"
        for options in self.modes():
            for option in (f"-Wl,-T{script}", f"-Wl,-T,{script}", f"-Wl,--script={script}"):
                with self.subTest(option, **options):
                    script.write_text(SECTION.format(1))
                    self.wrap(option)
                    self.assert_changes(lambda: script.write_text(SECTION.format(2)), **options)

    def test_a_library_is_an_input(self):
        for options in self.modes():
            for option in (f"-L{self.folder} -lnumber", f"-Wl,{self.folder}/libnumber.a"):
                with self.subTest(option, **options):
                    self.library(1)
                    self.wrap("-Wl,-u,crank_get", option)
                    self.assert_changes(lambda: self.library(2), **options)

    def test_a_library_that_now_comes_first_is_an_input(self):
        first = self.root / "first"
        first.mkdir()
        self.library(1)
        self.wrap("-Wl,-u,crank_get", f"-L{first} -L{self.folder} -lnumber")
        self.assert_changes(lambda: self.library(2, first / "libnumber.a"))

    def test_a_library_behind_a_link_is_an_input(self):
        link = self.root / "current"
        for name, value in (("one", 1), ("two", 2)):
            (self.root / name / "below").mkdir(parents=True)
            self.library(value, self.root / name / "libnumber.a")
        link.symlink_to("one/below")
        self.wrap("-Wl,-u,crank_get", f"-L{link}/.. -lnumber")
        def turn():
            link.unlink()
            link.symlink_to("two/below")
        self.assert_changes(turn)

    def test_a_script_named_from_the_working_folder_is_an_input(self):
        self.addCleanup(os.chdir, os.getcwd())
        for name, value in (("one", 1), ("two", 2)):
            (self.root / name).mkdir()
            (self.root / name / "extra.ld").write_text(SECTION.format(value))
        self.wrap("-Wl,-T,extra.ld")
        os.chdir(self.root / "one")
        self.assert_changes(lambda: os.chdir(self.root / "two"))

    def test_a_working_folder_that_is_gone_is_not_needed(self):
        self.addCleanup(os.chdir, os.getcwd())
        gone = self.root / "gone"
        gone.mkdir()
        os.chdir(gone)
        gone.rmdir()
        self.assert_reused()

    def test_options_from_a_file_are_inputs(self):
        options = self.root / "options"
        options.write_text("-z stack-size=65536\n")
        def change(): options.write_text("-z stack-size=131072\n")
        self.wrap(f"$(printf -- '-Wl,'; tr ' ' ',' < {options})")
        self.assert_changes(change)
        # The linker reads this one and does not list it, so nothing is reused.
        options.write_text("-z stack-size=65536\n")
        self.wrap(f"-Wl,@{options}")
        self.assert_changes(change, reused=False)

    def test_the_environment_of_the_linker_is_an_input(self):
        self.addCleanup(os.environ.pop, "LD_RUN_PATH", None)
        self.assert_changes(lambda: os.environ.update(LD_RUN_PATH="/opt/crank-test"))

    def test_a_linker_that_lists_no_inputs_still_links(self):
        linker = self.root / "tools" / "ld"
        linker.write_text(f'#!/bin/sh\nfor word in "$@"; do case "$word" in --dependency-file*) exit 1;; esac; done\nexec "{shutil.which("ld", path=os.defpath)}" "$@"\n')
        linker.chmod(0o755)
        self.wrap(f"--ld-path={linker}")
        first, second = self.build(), self.build()
        self.assertEqual(first[0], second[0])
        self.assertEqual(list(self.output.rglob("link-*.json")), [])

    @unittest.skipUnless(shutil.which("wasm-ld"), "wasm-ld required")
    def test_what_a_wrapper_adds_to_a_wasm_link_is_an_input(self):
        options = self.root / "options"
        names = self.root / "names"
        names.write_text("crank_absent\n")
        self.wrap(f"$(cat {options}) -Wl,--allow-undefined-file={names}")
        options.write_text("-Wl,--export-table\n")
        modules = self.output / ".native-cache" / "wasm-modules"
        self.build(target="wasm")
        self.build(target="wasm")
        self.assertEqual(len(list(modules.iterdir())), 1)
        names.write_text("crank_other\n")
        self.build(target="wasm")
        self.assertEqual(len(list(modules.iterdir())), 2)
        self.assert_changes(lambda: options.write_text("-Wl,--growable-table\n"), reused=False, target="wasm")
        options.write_text("--export-table\n")
        self.wrap(f"-Wl,@{options}")
        self.assert_changes(lambda: options.write_text("--growable-table\n"), reused=False, target="wasm")


if __name__ == "__main__":
    unittest.main()
