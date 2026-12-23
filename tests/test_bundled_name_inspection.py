"""crank api and crank doc accept core:name and base:name and read what an import of that name reads."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import BASE_MODULES, COMPILER_ENUMS, COMPILER_MODULES, in_bundled_folder, resolve_import
from crank_lang.semantics.module_interface import Interface
from crank_lang.tooling.bundled_names import bundled_file, bundled_names, is_bundled_name

ROOT = Path(__file__).resolve().parents[1]

# The name, and the code an import of the same spelling would give where it has one.
INVALID = {
    "core:nope": "E202",            # no such module
    "core:FS": "E202",              # exact spelling, also where the file system folds case
    "core:atomic": "E202",          # lives in base/ and is not served under core:
    "base:simd": "E202",            # provided by the compiler, no source file
    "base:ptr": "E202",
    "base:fs": "E292",              # exists, but not freestanding
    "base:nope": "E292",
    "core:": "E290",
    "base:": "E290",
    "core:fs.crk": "E290",          # a name, not a file name
    "core:../core/fs": "E290",      # no traversal
    "core:..": "E290",
    "core:/etc/passwd": "E290",     # no absolute path
    "core:fs/": "E290",
    "core://fs": "E290",
    "core:fs\\mem": "E290",
    "core:fs\x00": "E290",
    "core:fs\n": "E290",
    "core: fs": "E290",
    "core:fs as f": "E290",         # an alias belongs to an import
    'core:fs"asf': "E290",
    "core:fs;": "E290",
    "core:9p": "E290",
    "core:f\u00e9": "E290",          # ASCII identifiers only
    "core:core:fs": "E290",
}


def crank(*arguments, cwd=None):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], capture_output=True, text=True, cwd=cwd)


class ResolutionTest(unittest.TestCase):
    def test_names_resolve_as_their_imports_do(self):
        self.assertEqual(bundled_file("core:fs"), ROOT / "core" / "fs.crk")
        self.assertEqual(bundled_file("base:mem"), ROOT / "core" / "mem.crk")
        self.assertEqual(bundled_file("base:atomic"), ROOT / "base" / "atomic.crk")
        names = bundled_names()
        self.assertEqual(names, sorted(names, key=lambda name: (name.startswith("base:"), name)))
        self.assertEqual({name for name in names if name.startswith("base:")}, {f"base:{name}" for name in BASE_MODULES})
        for name in names:
            for target in (None, "native", "wasm"):
                with self.subTest(name, target=target):
                    path = bundled_file(name, target)
                    self.assertEqual(path, resolve_import(None, name, target=target or "native"))
                    self.assertTrue(path.is_file() and in_bundled_folder(path), path)

    def test_only_core_and_base_spellings_are_names(self):
        for spelling in ("core:fs", "base:mem", "core:", "base:../x", "core:nope"):
            self.assertTrue(is_bundled_name(spelling), spelling)
        for spelling in ("core/fs.crk", "./core:fs", "/core:fs", "vendor:json", "project:main", "C:core.crk",
                         "C:\\core\\fs.crk", "Core:fs", " core:fs", "core", "", None):
            self.assertFalse(is_bundled_name(spelling), spelling)

    def test_invalid_names_have_codes(self):
        for spelling, code in INVALID.items():
            for target in (None, "wasm"):
                with self.subTest(spelling, target=target):
                    with self.assertRaises(Fault) as caught:
                        bundled_file(spelling, target)
                    self.assertEqual(caught.exception.diagnostic.code, code)
                    self.assertTrue(caught.exception.diagnostic.hint)
        self.assertEqual(set(COMPILER_MODULES) - {f"base:{name}" for name in ("simd", "source", "ptr", "c")}, set())
        for name in COMPILER_MODULES:
            with self.assertRaises(Fault) as caught: bundled_file(name)
            self.assertEqual(caught.exception.diagnostic.code, "E202")

    def test_a_close_name_is_suggested_in_a_fixed_order(self):
        with self.assertRaises(Fault) as caught: bundled_file("core:jsn")
        self.assertIn("Did you mean core:json", caught.exception.diagnostic.hint)

    def test_an_unknown_target_is_refused(self):
        with self.assertRaises(ValueError): bundled_file("core:fs", "windows-msvc")

    def test_a_name_loads_bundled_files_only(self):
        for name in ("core:fs", "base:pool"):
            with self.subTest(name):
                named, direct = Interface(bundled_file(name)), Interface(resolve_import(None, name))
                self.assertEqual(named.files, direct.files)
                for file in map(Path, named.files):
                    self.assertTrue(in_bundled_folder(file) or file.parent == COMPILER_ENUMS, file)


class CommandLineTest(unittest.TestCase):
    def same(self, named, direct):
        named, direct = crank(*named), crank(*direct)
        self.assertEqual((named.returncode, named.stdout, named.stderr), (direct.returncode, direct.stdout, direct.stderr))
        return named

    def test_api_prints_what_the_file_prints(self):
        file = ROOT / "core" / "fs.crk"
        for flags in ((), ("--json",), ("--declared",), ("--effects",), ("--effects", "--json"), ("--target", "wasm")):
            with self.subTest(flags=flags):
                shown = self.same(("api", "core:fs", *flags), ("api", file, *flags))
                self.assertEqual(shown.returncode, 0, shown.stderr)
                self.assertTrue(shown.stdout)
        shown = self.same(("api", "base:atomic"), ("api", ROOT / "base" / "atomic.crk"))
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(crank("api", "base:mem", "--json").stdout)["module"], "core:mem")

    def test_doc_prints_what_the_file_prints(self):
        # core:fs has item documentation that the check reports, so the status is compared as well.
        for name, file in (("core:fs", ROOT / "core" / "fs.crk"), ("base:mem", ROOT / "core" / "mem.crk")):
            for flags in ((), ("--json",), ("--target", "wasm", "--json"), ("--target", "windows-msvc")):
                with self.subTest(name, flags=flags):
                    shown = self.same(("doc", name, *flags), ("doc", file, *flags))
                    if "--json" in flags: self.assertIn("items", json.loads(shown.stdout))

    def test_check_and_compare(self):
        with tempfile.TemporaryDirectory() as held:
            saved = Path(held) / "fs.txt"
            saved.write_text(crank("api", "core:fs").stdout)
            same = crank("api", "core:fs", "--check", saved)
            self.assertEqual((same.returncode, same.stdout, same.stderr), (0, "", ""))
            saved.write_text(saved.read_text() + "pub fn gone()\n")
            differs = crank("api", "core:fs", "--check", saved)
            self.assertEqual(differs.returncode, 1)
            self.assertIn("+++ core:fs\n", differs.stdout)
            self.assertIn("-pub fn gone()", differs.stdout)
        file = ROOT / "core" / "fs.crk"
        for new, old in (("core:fs", file), (file, "core:fs"), ("core:fs", "core:fs")):
            with self.subTest(new=new, old=old):
                compared = crank("api", new, "--compare", old)
                self.assertEqual((compared.returncode, compared.stdout), (0, "core:fs -> core:fs  unchanged\n"), compared.stderr)

    def test_invalid_names_are_coded_errors(self):
        for spelling in ("core:nope", "base:fs", "base:simd", "core:../core/fs", "core:fs.crk", "core:/etc/passwd"):
            code = INVALID[spelling]
            with self.subTest(spelling):
                shown = crank("api", spelling, "--json")
                self.assertEqual((shown.returncode, shown.stdout), (1, ""))
                self.assertTrue(shown.stderr.startswith(f"error[{code}]: "), shown.stderr)
                self.assertIn("\n  help: ", shown.stderr)
                self.assertNotIn("Errno", shown.stderr)
                self.assertNotIn("Traceback", shown.stderr)
        text = crank("doc", "core:nope")
        self.assertEqual((text.returncode, text.stdout), (1, ""))
        self.assertTrue(text.stderr.startswith("error[E202]: Unknown bundled module core:nope\n"), text.stderr)
        document = crank("doc", "core:../core/fs", "--json")
        self.assertEqual((document.returncode, document.stderr), (1, ""))
        report = json.loads(document.stdout)
        self.assertEqual((report["ok"], report["items"], report["examples"]), (False, [], []))
        self.assertEqual([issue["code"] for issue in report["diagnostics"]], ["E290"])
        self.assertEqual(set(report["diagnostics"][0]), {"code", "message", "hint"})
        compared = crank("api", ROOT / "core" / "fs.crk", "--compare", "core:nope")
        self.assertEqual((compared.returncode, compared.stdout), (1, ""))
        self.assertTrue(compared.stderr.startswith("error[E202]: "), compared.stderr)

    def test_flags_keep_their_limits(self):
        for flags in (("--declared", "--effects"), ("--check", "a.txt", "--compare", "core:fs"), ("--target", "windows-msvc"),
                      ("--target", "arm"), ("--write",)):
            with self.subTest(flags=flags):
                refused = crank("api", "core:fs", *flags)
                self.assertEqual((refused.returncode, refused.stdout), (2, ""))
        saved = crank("api", "core:fs", "--check", "core:fs")
        self.assertEqual((saved.returncode, saved.stdout), (1, ""))
        self.assertIn("--check reads a saved copy from a file", saved.stderr)
        # base and core cannot be rebound, and another root changes nothing.
        with tempfile.TemporaryDirectory() as held:
            (Path(held) / "fs.crk").write_text("pub fn planted() {}\n")
            rebound = crank("api", "core:fs", "--collection", f"core={held}")
            self.assertEqual((rebound.returncode, rebound.stdout), (1, ""))
            self.assertIn("cannot be rebound", rebound.stderr)
            self.same(("api", "core:fs", "--collection", f"fs={held}", "--unlocked"), ("api", ROOT / "core" / "fs.crk"))

    def test_the_working_directory_grants_nothing(self):
        expected = {command: crank(*command, ROOT / "core" / "fs.crk") for command in (("api",), ("doc", "--json"))}
        with tempfile.TemporaryDirectory() as held:
            folder = Path(held)
            (folder / "evil").mkdir()
            (folder / "evil" / "fs.crk").write_text("pub fn planted() {}\n")
            (folder / "core").mkdir()
            (folder / "core" / "fs.crk").write_text("pub fn planted() {}\n")
            (folder / "crank.toml").write_text('[collections]\ncore = "evil"\nbase = "evil"\n\n[permissions]\nproject = ["unsafe", "extern"]\n')
            (folder / "main.crk").write_text("fn main() {}\n")
            if os.name != "nt": (folder / "core:fs").write_text("pub fn planted() {}\n")
            before = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))
            for command, direct in expected.items():
                with self.subTest(command=command):
                    named = crank(command[0], "core:fs", *command[1:], cwd=folder)
                    self.assertEqual((named.returncode, named.stdout, named.stderr), (direct.returncode, direct.stdout, direct.stderr))
                    self.assertNotIn("planted", named.stdout)
            self.assertEqual(sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*")), before)

    def test_paths_are_unchanged(self):
        with tempfile.TemporaryDirectory() as held:
            missing = crank("api", "vendor:json", cwd=held)
            self.assertEqual(missing.returncode, 1)
            self.assertNotIn("error[", missing.stderr)
            self.assertEqual(crank("doc", "--json", cwd=held).returncode, 1)  # no project entry: still not a name
            if os.name != "nt":
                # A file of that literal name is still reachable, spelled as a path.
                (Path(held) / "core:fs").write_text("pub fn planted() {}\n")
                literal = crank("api", "./core:fs", cwd=held)
                self.assertEqual((literal.returncode, literal.stdout), (0, "pub fn planted()\n"), literal.stderr)
                self.assertNotIn("planted", crank("api", "core:fs", cwd=held).stdout)


if __name__ == "__main__":
    unittest.main()
