"""CRANK_NATIVE_OBJECT_CACHE: objects shared between output folders, with the real Clang."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.modules import compile_path

VARIABLE = native_build.OBJECT_CACHE_VARIABLE
ROOT = Path(__file__).resolve().parents[1]


def direct_clang():
    """The folder of the compiler itself: the clang on PATH may be a script, which is never shared."""
    if not sys.platform.startswith("linux") or not shutil.which("clang"): return None
    found = subprocess.run(["clang", "-print-prog-name=clang"], capture_output=True, text=True).stdout.strip()
    path = Path(found)
    return path.parent if path.is_absolute() and path.is_file() and path.read_bytes()[:4] == b"\x7fELF" else None


CLANG = direct_clang()


@unittest.skipUnless(CLANG, "An ELF Clang on Linux required")
class SharedObjectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.shared = self.root / "shared"
        self.main, self.dep = self.root / "main.crk", self.root / "dep.crk"
        self.main.write_text("import dep.{twice}\nfn main()->i32 {return twice(11)}")
        self.dep.write_text("export fn twice(n:i32)->i32 {return n * 2}")
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith(("CCC_", "CLANG_")) and name not in {"LD_PRELOAD", "LD_AUDIT"}}
        environment.update({"PATH": f"{CLANG}:{os.environ['PATH']}", VARIABLE: str(self.shared)})
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def checker(self):
        _, checker, diagnostics, _ = compile_path(self.main)
        self.assertEqual(diagnostics, [])
        return checker

    def compile(self, name, target="native", **options):
        """Build into the folder name; returns how many objects Clang compiled."""
        self.output = self.root / name
        with patch("crank_lang.backends.c.native_build.run", wraps=native_build.run) as compiler:
            build(self.checker(), self.output, target=target, **options)
        self.report = json.loads((self.output / ".native-cache/build.json").read_text())
        return sum("-c" in call.args[0] and "-###" not in call.args[0] for call in compiler.call_args_list)

    def entries(self):
        return sorted(self.shared.glob("*.obj"))

    def execute(self, expected):
        self.assertEqual(subprocess.run([self.output / "program"], timeout=60).returncode, expected)

    def files(self):
        return {name: (self.output / name).read_bytes() for name in ("program", "module.so")}

    def test_a_new_output_folder_compiles_nothing_and_gives_the_same_files(self):
        for options in ({}, {"optimize": True}, {"optimize": True, "native_lto": "auto"}):
            with self.subTest(options=options):
                label = "-".join(map(str, options.values()))
                count = self.compile("a" + label, **options)
                self.assertGreater(count, 0)
                self.assertEqual(self.report["shared_cache"], "used")
                first, keys = self.files(), [unit["key"] for unit in self.report["units"]]
                self.assertEqual(self.compile("b" + label, **options), 0)
                self.assertTrue(all(unit["shared"] and unit["reused"] for unit in self.report["units"]))
                self.assertEqual([unit["key"] for unit in self.report["units"]], keys)
                self.assertEqual(self.files(), first)
                self.execute(22)
                # The output folder now stands on its own.
                with patch.dict(os.environ, {VARIABLE: ""}):
                    self.assertEqual(self.compile("b" + label, **options), 0)

    def test_the_result_equals_a_build_without_the_cache(self):
        self.compile("warm")
        self.compile("shared")
        shared = self.files()
        with patch.dict(os.environ):
            del os.environ[VARIABLE]
            self.assertGreater(self.compile("plain"), 0)
        self.assertNotIn("shared_cache", self.report)
        self.assertFalse(any("shared" in unit for unit in self.report["units"]))
        self.assertEqual(self.files(), shared)

    def test_unset_or_empty_touches_no_folder(self):
        with patch.dict(os.environ, {VARIABLE: ""}):
            self.compile("a")
            self.assertGreater(self.compile("b"), 0)
        self.assertFalse(self.shared.exists())

    def test_an_edit_compiles_only_its_module_in_a_new_folder(self):
        self.compile("a")
        self.dep.write_text("export fn twice(n:i32)->i32 {return n * 3}")
        self.assertEqual(self.compile("b"), 1)
        self.execute(33)

    def test_options_headers_and_libraries_are_in_the_key(self):
        count = self.compile("a")
        self.assertGreater(self.compile("release", optimize=True), 0)
        self.assertEqual(self.compile("pie", native_artifact="exe"), count)
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1"}):
            self.assertEqual(self.compile("environment"), count)
        find = native_build.SharedObjectCache._state
        with patch.object(native_build.SharedObjectCache, "_state", staticmethod(lambda path: (*find(path), "new"))):
            self.assertEqual(self.compile("library"), count)
        self.assertEqual(self.compile("same"), 0)

    def test_an_include_of_one_unit_alone_is_in_its_key(self):
        """The common header does not name it, so the key in the output folder misses it."""
        header = self.root / "own.h"
        header.write_text("#define OWN 1\n")
        generate = CBackend.generate
        def with_include(emitter):
            result = generate(emitter)
            emitter.native_modules = {name: f'#include "{header}"\n{body}' if name == str(self.dep) else body
                                      for name, body in emitter.native_modules.items()}
            return result
        with patch.object(CBackend, "generate", with_include):
            self.assertGreater(self.compile("a"), 0)
            self.assertEqual(self.compile("b"), 0)
            header.write_text("#define OWN 2\n")
            self.assertEqual(self.compile("c"), 1)

    def test_a_header_that_changes_during_the_build_is_not_published(self):
        compile_object = native_build._compile_object
        def changing(*args):
            result = compile_object(*args)
            header.write_text("#define VERSION 2\n")
            return result
        header = self.root / "tool.h"
        header.write_text("#define VERSION 1\n")
        generate = CBackend.generate
        def with_header(emitter):
            result = generate(emitter)
            emitter.native_header += f'#include "{header}"\n'
            return result
        with patch.object(CBackend, "generate", with_header), \
                patch("crank_lang.backends.c.native_build._compile_object", changing):
            self.compile("a")
        self.assertEqual(self.entries(), [])

    def test_damaged_entries_are_compiled_again_and_repaired(self):
        count = self.compile("a")
        whole = {path: path.read_bytes() for path in self.entries()}
        self.assertEqual(len(whole), count)
        other = list(whole.values())
        damage = {
            "flipped": lambda path, data: path.write_bytes(data[:-1] + bytes([data[-1] ^ 1])),
            "truncated": lambda path, data: path.write_bytes(data[:-7]),
            "longer": lambda path, data: path.write_bytes(data + b"x"),
            "empty": lambda path, data: path.write_bytes(b""),
            "not json": lambda path, data: path.write_bytes(b"\xff\xfe\n" + data),
            "wrong types": lambda path, data: path.write_bytes(b"[1]\n"),
            "another entry": lambda path, data: path.write_bytes(next(x for x in other if x != data)),
            "writable by others": lambda path, data: path.chmod(0o666),
        }
        for name, change in damage.items():
            with self.subTest(name):
                for path, data in whole.items(): change(path, data)
                self.assertEqual(self.compile("out " + name), count)
                self.execute(22)
                self.assertEqual({path: path.read_bytes() for path in self.entries()}, whole)
        for path in whole:
            target = self.root / path.name
            path.replace(target)
            path.symlink_to(target)
        self.assertEqual(self.compile("links"), count)
        self.assertFalse(any(path.is_symlink() for path in self.entries()))

    def test_a_damaged_output_does_not_reach_the_shared_folder(self):
        self.compile("a")
        self.compile("b")
        whole = {path: path.read_bytes() for path in self.entries()}
        for path in (self.output / ".native-cache").glob("*.o"):
            with path.open("r+b") as stream: stream.write(b"damaged")
        self.assertEqual({path: path.read_bytes() for path in self.entries()}, whole)
        self.assertEqual(self.compile("b"), 0)
        self.execute(22)

    def test_uncertain_builds_bypass_the_folder_and_say_why(self):
        script = self.root / "tools"
        script.mkdir()
        (script / "clang").write_text(f'#!/bin/sh\nexec {CLANG}/clang "$@"\n')
        (script / "clang").chmod(0o755)
        cases = [("script", {"PATH": f"{script}:{os.environ['PATH']}"}, {}, "the compiler is a script"),
                 ("override", {"CCC_OVERRIDE_OPTIONS": "#"}, {}, "CCC_OVERRIDE_OPTIONS is set"),
                 ("native", {}, {"optimize": True, "target_cpu": "native"},
                  "the options depend on the CPU of this machine")]
        for name, environment, options, reason in cases:
            with self.subTest(name), patch.dict(os.environ, environment):
                self.assertGreater(self.compile(name, **options), 0)
                self.assertEqual(self.report["shared_cache"], reason)
                self.execute(22)
        with patch("crank_lang.backends.c.native_build.host_target", return_value=native_build.MACHO):
            self.assertIsNotNone(native_build.SharedObjectCache.from_environment().reason)
        self.assertEqual(self.entries(), [])

    def test_a_unit_with_the_time_of_the_build_is_not_shared(self):
        generate = CBackend.generate
        def with_time(emitter):
            result = generate(emitter)
            emitter.native_modules[str(self.dep)] += '\nconst char *uni_test_time(void) { return __TIME__; }\n'
            return result
        with patch.object(CBackend, "generate", with_time):
            self.compile("a")
            self.assertEqual(self.compile("b"), 1)

    def test_an_unsafe_folder_is_an_error_before_any_compile(self):
        self.shared.mkdir()
        self.shared.chmod(0o777)
        file = self.root / "file"
        file.write_text("")
        for value, message in (("relative", "absolute path"), (str(self.shared), "no other user"),
                               (str(file), "cannot use")):
            with self.subTest(value), patch.dict(os.environ, {VARIABLE: value}), \
                    patch("crank_lang.backends.c.native_build._compile_object") as compiler:
                with self.assertRaisesRegex(ValueError, f"{VARIABLE}.*{message}"): self.compile("out")
                compiler.assert_not_called()

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes everywhere")
    def test_a_folder_that_cannot_be_written_only_loses_the_reuse(self):
        self.shared.mkdir(mode=0o500)
        self.addCleanup(self.shared.chmod, 0o700)
        self.assertGreater(self.compile("a"), 0)
        self.execute(22)
        self.assertEqual(self.entries(), [])

    def test_a_failed_compile_shares_no_object_of_its_own(self):
        real = native_build._compile_object
        def failing(name, *args):
            if name == "module:" + str(self.dep): raise ValueError("injected")
            return real(name, *args)
        with patch("crank_lang.backends.c.native_build._compile_object", failing), \
                self.assertRaisesRegex(ValueError, "injected"):
            self.compile("a")
        self.assertFalse(list((self.root / "a/.native-cache").glob("tmp*")))
        self.assertGreaterEqual(self.compile("b"), 1)
        self.execute(22)
        self.assertEqual(self.compile("c"), 0)

    def test_staged_and_direct_builds_share(self):
        self.compile("a")
        build(self.checker(), self.root / "b", target="wasm", wasm_memory_pages=3)
        self.assertEqual(self.compile("b", target="both"), 0)
        self.execute(22)
        for unit in self.report["units"]: self.assertTrue(Path(unit["object"]).is_file())

    def test_processes_that_build_at_once_agree(self):
        def command(name):
            return subprocess.run([sys.executable, ROOT / "crank", "build", self.main, "-o", self.root / name,
                                   "--target", "native"], capture_output=True, text=True, timeout=120)
        with ThreadPoolExecutor(3) as pool:
            for done in pool.map(command, ("p0", "p1", "p2")): self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({path.suffix for path in self.shared.iterdir()}, {".obj"})
        self.assertEqual(self.compile("p3"), 0)
        self.execute(22)

    def test_the_folder_is_bounded_and_other_files_stay(self):
        self.compile("a")
        entries = self.entries()
        for path in entries: os.utime(path, (1, 1))
        unrelated = self.shared / ".new-other"
        unrelated.write_text("unrelated")
        os.utime(unrelated, (1, 1))
        kept = self.shared / "notes.txt"
        kept.write_text("mine")
        stale = self.shared / (native_build.SHARED_TEMPORARY + "x")
        stale.write_text("")
        os.utime(stale, (1, 1))
        self.dep.write_text("export fn twice(n:i32)->i32 {return n * 3}")
        with patch.object(native_build, "SHARED_CACHE_BYTES", 1 << 14):
            self.compile("b")
        self.assertLessEqual(sum(path.stat().st_size for path in self.entries()), 1 << 14)
        self.assertTrue(kept.exists())
        self.assertEqual(unrelated.read_text(), "unrelated")
        self.assertFalse(stale.exists())
        self.execute(33)


if __name__ == "__main__":
    unittest.main()
