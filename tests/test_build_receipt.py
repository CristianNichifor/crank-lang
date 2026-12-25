"""crank build stops when its output is current, and never takes one for current that is not."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import gc
import io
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

import crank
from crank_lang.backends.c import native_build
from crank_lang.frontend import lockfile, modules
from crank_lang.tooling import build_receipt

ROOT = Path(__file__).resolve().parents[1]
MAIN = 'import dep.{twice}\nfn main() -> i32 {\n    unsafe { let _unused: i32 = 1 }\n    return twice(0)\n}\n'
DEP = 'pub fn twice(n: i32) -> i32 { return n * 2 }\n'
AGE = 0.05


@unittest.skipUnless(build_receipt.supported(), "receipts are kept on Linux")
class Receipts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root / "out"
        self.main, self.dep = self.root / "main.crk", self.root / "dep.crk"
        self.main.write_text(MAIN)
        self.dep.write_text(DEP)
        # Tools and headers of a test are new. A build may not trust them until they are older than this.
        margin = patch.object(build_receipt, "MARGIN", AGE)
        margin.start()
        self.addCleanup(margin.stop)
        linked = patch.object(native_build, "LINK_MARGIN", AGE)
        linked.start()
        self.addCleanup(linked.stop)
        self.addCleanup(modules._cli_collections.clear)
        self.addCleanup(lockfile.set_unlocked, lockfile.unlocked())
        if gc.isenabled(): self.addCleanup(gc.enable)
        self.options = ["--target", "wasm", "--wasm-backend", "direct"]

    def crank(self, *words, file=None):
        """(whether the program was compiled, status, output, errors) of crank build."""
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(modules, "_compile_path_owned", wraps=modules._compile_path_owned) as compiled:
            with redirect_stdout(output), redirect_stderr(errors):
                status = crank.main(["build", str(file or self.main), *self.options, "--cache", "on", "-o", str(self.output), *words])
        return bool(compiled.call_count), status, output.getvalue(), errors.getvalue()

    def assert_builds(self, *words, status=0, file=None):
        found = self.crank(*words, file=file)
        self.assertEqual(found[1], status, found[3])
        if not status: self.assertTrue(found[0], "an output that is not current was taken for current")
        return found

    def assert_current(self, *words, file=None):
        found = self.crank(*words, file=file)
        self.assertEqual(found[:2], (False, 0), found[3])
        return found

    def settle(self, *words):
        """Build until the output is current."""
        time.sleep(2 * AGE)
        self.crank(*words)
        return self.assert_current(*words)

    def assert_changes(self, change, *words):
        """After change the next build compiles, and the one after it is current again."""
        self.settle(*words)
        change()
        time.sleep(2 * AGE)
        self.assert_builds(*words)
        self.assert_current(*words)


class SourceTests(Receipts):
    def test_an_unchanged_build_prints_the_same_and_writes_nothing(self):
        first = self.assert_builds()
        self.assertIn("warning[W370]", first[3])
        before = {path: (path.stat().st_mtime_ns, path.stat().st_ino) for path in self.output.rglob("*")}
        self.assertEqual(self.assert_current()[1:], first[1:])
        self.assertEqual({path: (path.stat().st_mtime_ns, path.stat().st_ino) for path in self.output.rglob("*")}, before)

    def test_a_file_written_again_with_the_same_text_is_no_change(self):
        self.assert_builds()
        self.dep.write_text(DEP)
        self.assert_current()

    def test_each_source_is_an_input(self):
        self.assert_changes(lambda: self.dep.write_text(DEP.replace("* 2", "* 3")))
        self.assert_changes(lambda: self.main.write_text(MAIN.replace("twice(0)", "twice(4)")))

    def test_windows_line_ends_are_compiled_and_compared(self):
        self.dep.write_bytes(DEP.replace(";", "\n").encode().replace(b"\n", b"\r\n"))
        self.assert_changes(lambda: self.dep.write_bytes(DEP.replace("* 2", "* 3").encode().replace(b"\n", b"\r\n")))

    def test_a_file_that_was_looked_for_and_missing_is_an_input(self):
        self.settle()
        (self.root / "dep.wasm.crk").write_text(DEP)
        self.assert_builds(status=1)  # E298: two files for one module
        self.dep.unlink()
        self.assert_builds()
        self.assert_current()

    def test_configuration_is_an_input(self):
        config = self.root / "crank.toml"
        self.assert_changes(lambda: config.write_text('[permissions]\nproject = ["unsafe"]\n'))
        self.assert_changes(lambda: config.write_text('[permissions]\nproject = ["unsafe", "output"]\n'))
        self.settle()
        config.rename(self.root / "CRANK.toml")
        self.assert_builds(status=1)

    def test_the_folder_behind_a_collection_is_an_input(self):
        for name, factor in (("one", 2), ("two", 5)):
            (self.root / name).mkdir()
            (self.root / name / "math.crk").write_text(DEP.replace("* 2", f"* {factor}"))
        link = self.root / "lib"
        link.symlink_to("one")
        self.main.write_text('import "lib:math" as math\nfn main() -> i32 { return math.twice(0) }\n')
        def turn():
            link.unlink()
            link.symlink_to("two")
        self.assert_changes(turn, "--collection", f"lib={link}", "--unlocked")

    def test_a_source_that_changed_while_it_was_compiled_leaves_no_receipt(self):
        real = modules.ModuleLoader.read_source
        def changing(loader, path):
            # The build noted one text, compiles another, and the first is there again at the end.
            if Path(path) != self.dep: return real(loader, path)
            self.dep.write_text(DEP.replace("* 2", "* 9"))
            try: return real(loader, path)
            finally: self.dep.write_text(DEP)
        with patch.object(modules.ModuleLoader, "read_source", changing): self.assert_builds()
        self.assert_builds()

    def test_every_file_that_a_build_opens_is_in_its_receipt(self):
        watch = ("import sys; sys.path.insert(0, sys.argv[1]); import crank; opened = set()\n"
                 "sys.addaudithook(lambda event, args: opened.add(str(args[0])) if event == 'open' and isinstance(args[0], (str, bytes)) or "
                 "event == 'open' and hasattr(args[0], '__fspath__') else None)\n"
                 "status = crank.main(sys.argv[2:]); print(*sorted(opened), sep='\\n', file=sys.stderr); sys.exit(status)")
        (self.root / "crank.toml").write_text('[collections]\nlib = "lib"\n')
        (self.root / "lib").mkdir()
        (self.root / "lib" / "more.crk").write_text(DEP)
        self.main.write_text('import "lib:more"\nimport "core:text"\nfn main() -> i32 { return more.twice(0) }\n')
        subprocess.run([sys.executable, str(ROOT / "crank"), "lock", str(self.root)], check=True, capture_output=True)
        for target in (self.options, *([[]] if shutil.which("clang") else [])):
            done = subprocess.run([sys.executable, "-c", watch, str(ROOT), "build", str(self.main), "--cache", "on", "-o", str(self.output), *target],
                                  capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(done.returncode, 0, done.stderr)
            receipt = build_receipt.read(self.output / build_receipt.RECEIPT)
            known = {os.path.realpath(path) for path in (*receipt["asked"], *receipt["tools"])}
            self.assertIn(str(self.root / "crank.lock"), known)
            allowed = (str(self.output), str(ROOT / "crank_lang"), str(ROOT / "runtime"), sys.prefix, sys.base_prefix, "/dev/", "/proc/")
            missing = [path for path in done.stderr.splitlines()
                       if path.startswith("/") and os.path.realpath(path) not in known and not path.startswith(allowed)]
            self.assertEqual(missing, [])


def symlinks():
    """Whether this system lets us make links; Windows often does not."""
    with tempfile.TemporaryDirectory() as folder:
        try: os.symlink("nowhere", Path(folder) / "link")
        except (OSError, NotImplementedError): return False
    return True


@unittest.skipUnless(symlinks(), "links required")
class LinkTests(Receipts):
    """Two trees, one and two, whose programs differ, and a link that turns from one to the other."""

    def setUp(self):
        super().setUp()
        for name, factor in (("one", 2), ("two", 5)):
            (self.root / name / "below").mkdir(parents=True)
            (self.root / name / "main.crk").write_text(MAIN.replace("twice(0)", f"twice({factor})"))
            (self.root / name / "dep.crk").write_text(DEP)
        self.link = self.root / "current"

    def turned(self, target):
        """A change that lets the link lead to target."""
        def change():
            self.link.unlink()
            self.link.symlink_to(target)
        return change

    def check(self, main, before, after, *words):
        self.main = main
        self.link.symlink_to(before)
        self.assert_changes(self.turned(after), *words)
        cached = {path.name: path.read_bytes() for path in self.output.glob("module.*")}
        self.assert_builds("--cache", "off", *words)
        self.assertEqual({path.name: path.read_bytes() for path in self.output.glob("module.*")}, cached)

    def test_a_link_in_the_source_path_is_an_input(self):
        self.check(self.link / "main.crk", "one", "two")
        self.link.unlink()
        self.assert_builds(status=1)

    @unittest.skipUnless(shutil.which("clang"), "Clang required")
    def test_a_link_in_the_source_path_is_an_input_of_a_native_build(self):
        self.options = ["--target", "native"]
        self.check(self.link / "main.crk", "one", "two")

    def test_a_source_that_is_a_link_is_an_input(self):
        self.check(self.link, "one/main.crk", "two/main.crk")

    def test_a_source_path_that_goes_up_from_a_link_is_an_input(self):
        self.check(f"{self.link}/../main.crk", "one/below", "two/below")

    def test_a_relative_source_path_is_followed(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.root)
        self.check(Path("current/main.crk"), "one", "two")

    def test_a_collection_that_goes_up_from_a_link_is_an_input(self):
        for name, factor in (("one", 2), ("two", 5)): (self.root / name / "math.crk").write_text(DEP.replace("* 2", f"* {factor}"))
        self.main.write_text('import "lib:math" as math\nfn main() -> i32 { return math.twice(3) }\n')
        (self.root / "crank.toml").write_text('[collections]\nlib = "current/.."\n')
        self.check(self.main, "one/below", "two/below", "--unlocked")
        (self.root / "crank.toml").unlink()
        self.link.unlink()
        self.check(self.main, "one/below", "two/below", "--unlocked", "--collection", f"lib={self.link}/..")

    def test_a_source_path_that_turned_during_the_build_leaves_no_receipt(self):
        self.link.symlink_to("one")
        self.main = self.link / "main.crk"
        real = modules.ModuleLoader.read_source
        def turning(loader, path):
            self.turned("two")()
            return real(loader, path)
        with patch.object(modules.ModuleLoader, "read_source", turning): self.assert_builds()
        self.turned("one")()
        self.assert_builds()

    def test_a_configuration_that_leads_nowhere_is_refused(self):
        self.settle()
        (self.root / "crank.toml").symlink_to("absent")
        self.assert_builds(status=1)

    def test_hard_links_are_compared_by_what_they_hold(self):
        other = self.root / "other.crk"
        os.link(self.dep, other)
        self.assert_changes(lambda: other.write_text(DEP.replace("* 2", "* 3")))
        module, copy = self.output / "module.wasm", self.root / "copy.wasm"
        os.link(module, copy)
        self.assert_current()
        self.assert_changes(lambda: copy.write_bytes(b"other"))
        # A copy made of links is another output folder.
        moved = self.root / "moved"
        self.output.rename(moved)
        shutil.copytree(moved, self.output, copy_function=os.link)
        self.assert_builds()


class RequestTests(Receipts):
    def test_options_folder_and_environment_are_inputs(self):
        self.settle()
        self.assert_builds("--release")
        self.assert_current("--release")
        self.assert_builds()
        with patch.dict(os.environ, {"CPATH": str(self.root)}):
            self.assert_builds()
            self.assert_current()
        self.assert_builds()
        with patch.dict(os.environ, {"SHLVL": "77", "COLUMNS": "33"}): self.assert_current()

    def test_a_build_from_a_folder_that_is_gone_keeps_no_receipt(self):
        self.addCleanup(os.chdir, os.getcwd())
        gone = self.root / "gone"
        gone.mkdir()
        os.chdir(gone)
        gone.rmdir()
        for mode in ("on", "on", "verify", "off"): self.assert_builds("--cache", mode)
        self.assertFalse((self.output / build_receipt.RECEIPT).exists())

    def test_a_copied_output_is_not_current(self):
        self.settle()
        moved = self.root / "moved"
        self.output.rename(moved)
        shutil.copytree(moved, self.output)
        self.assert_builds()

    def test_commands_that_do_more_are_always_done(self):
        for words in (["--verify-ir"], ["--check-items"]):
            self.assert_builds(*words)
            self.assert_builds(*words)

    def test_off_builds_and_takes_the_receipt_back(self):
        self.settle()
        self.assert_builds("--cache", "off")
        self.assertFalse((self.output / build_receipt.RECEIPT).exists())

    def test_off_loads_nothing_of_the_receipts(self):
        script = "import sys, crank; status = crank.main(sys.argv[1:]); sys.exit(status or 'crank_lang.tooling.build_receipt' in sys.modules)"
        done = subprocess.run([sys.executable, "-c", script, "build", str(self.main), *self.options, "-o", str(self.output)],
                              capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_refused_build_with_off_leaves_nothing(self):
        self.output = self.root / "new" / "out"
        self.assertEqual(self.crank("--cache", "off", "--native-artifact", "exe")[1], 1)
        self.assertFalse((self.root / "new").exists())

    def test_verify_builds_and_finds_a_wrong_claim(self):
        self.settle()
        self.assert_builds("--cache", "verify")
        module, path = self.output / "module.wasm", self.output / build_receipt.RECEIPT
        module.write_bytes(module.read_bytes() + b"\0")
        receipt = build_receipt.read(path)
        receipt["outputs"] |= build_receipt.outputs_of([module])
        build_receipt.write(path, receipt)
        self.assert_current()  # what --cache verify is for
        self.assertIn("differs", self.assert_builds("--cache", "verify", status=1)[3])

    def claim(self, **changes):
        """Leave a receipt that says something else than the last build."""
        path = self.output / build_receipt.RECEIPT
        build_receipt.write(path, build_receipt.read(path) | changes)

    def test_verify_compares_what_a_build_says(self):
        self.settle()
        self.claim(said=[])
        self.assertEqual(self.assert_current()[3], "")
        self.assertIn("the warnings", self.assert_builds("--cache", "verify", status=1)[3])
        self.assertFalse((self.output / build_receipt.RECEIPT).exists())

    def test_verify_reports_a_build_that_now_fails_and_drops_the_receipt(self):
        self.settle()
        with patch.object(build_receipt.Recorder, "_holds", return_value=True):
            self.dep.write_text("pub fn twice(")
            self.assertIn("a new one fails", self.crank("--cache", "verify")[3])
        self.dep.write_text(DEP)
        self.assert_builds()

    def test_a_program_that_fails_is_no_wrong_claim(self):
        self.settle()
        self.dep.write_text("pub fn twice(")
        self.assertNotIn("a new one fails", self.assert_builds("--cache", "verify", status=1)[3])

    def test_verify_wants_the_folder_for_itself(self):
        import fcntl
        self.settle()
        handle = os.open(self.output, os.O_RDONLY)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_SH)
        self.assertIn("no other build uses", self.assert_builds("--cache", "verify", status=1)[3])

    def test_the_umask_is_an_input(self):
        self.settle()
        self.addCleanup(os.umask, os.umask(0o077))
        self.assert_builds()
        self.assert_current()


class OutputTests(Receipts):
    def test_a_damaged_missing_or_replaced_output_is_made_again(self):
        module = self.output / "module.wasm"
        self.settle()
        good = module.read_bytes()
        def restored(change):
            self.assert_changes(change)
            self.assertEqual(module.read_bytes(), good)
        restored(lambda: module.write_bytes(good[:-1] + bytes([good[-1] ^ 1])))
        restored(module.unlink)
        restored(lambda: (self.output / "module.ir.json").write_text("{}"))
        def linked():
            module.rename(self.root / "elsewhere")
            module.symlink_to(self.root / "elsewhere")
        self.settle()
        linked()
        self.assert_builds()

    def test_a_file_that_the_build_removes_is_noticed(self):
        self.assert_changes(lambda: (self.output / "build.json").write_text("{}"))
        self.assertFalse((self.output / "build.json").exists())

    def test_another_build_into_the_folder_is_noticed(self):
        other = self.root / "other.crk"
        other.write_text("fn main() -> i32 { return 7 }\n")
        self.settle()
        self.assert_builds(file=other)
        self.assert_builds()
        self.assert_current()

    def test_a_damaged_receipt_is_no_receipt(self):
        path = self.output / build_receipt.RECEIPT
        self.settle()
        for damage in (lambda text: text[:-9], lambda text: text.replace(b'"said"', b'"sung"'), lambda text: b"", lambda text: b"\xff\n{}"):
            path.write_bytes(damage(path.read_bytes()))
            self.assert_builds()
            self.assert_current()

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root writes everywhere")
    def test_a_folder_that_cannot_be_written_can_be_current(self):
        self.settle()
        self.output.chmod(0o555)
        try: self.assert_current()
        finally: self.output.chmod(0o755)

    def test_a_refused_build_leaves_nothing(self):
        self.output = self.root / "new" / "out"
        self.assertEqual(self.crank("--component", "--reuse-direct")[1], 1)
        self.main.write_text("fn main() -> i32 { return absent }\n")
        self.assertEqual(self.crank()[1], 1)
        self.assertFalse((self.root / "new").exists())
        self.main.write_text('import "core:process"\n' + MAIN)
        self.assertEqual(self.crank()[1], 1)
        self.assertFalse((self.root / "new").exists())

    def test_a_program_with_an_error_does_not_cost_the_receipt(self):
        self.settle()
        self.dep.write_text("pub fn twice(")
        self.assert_builds(status=1)
        self.dep.write_text(DEP)
        self.assert_current()


class CompilerTests(Receipts):
    def test_every_file_of_the_compiler_is_an_input(self):
        copy = self.root / "compiler"
        for name in ("crank_lang/ir", "crank_lang/__pycache__", "runtime/c"): (copy / name).mkdir(parents=True)
        for name in ("crank", "crank.py", "crank_lang/ir/ir.py", "runtime/c/c_runtime.h"): (copy / name).write_text("one")
        with patch.object(build_receipt, "COMPILER", copy):
            self.assert_changes(lambda: (copy / "crank_lang/ir/ir.py").write_text("two"))
            self.assert_changes(lambda: (copy / "runtime/c/c_runtime.h").write_text("two"))
            self.assert_changes(lambda: (copy / "crank_lang/ir/new.py").write_text(""))
            self.assert_changes((copy / "crank_lang/ir/new.py").unlink)
            self.settle()
            (copy / "crank_lang/__pycache__/ir.pyc").write_text("")
            self.assert_current()
        self.assert_builds()

    def test_another_python_is_another_compiler(self):
        self.settle()
        with patch.object(sys, "version", "4.0"): self.assert_builds()

    def test_a_compiler_that_changed_during_the_build_leaves_no_receipt(self):
        self.settle()
        with patch.object(build_receipt, "compiler_state", return_value=("new", time.time_ns())):
            self.assert_builds()
            self.assert_builds()


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class ToolTests(Receipts):
    def setUp(self):
        super().setUp()
        self.options = ["--target", "native"]
        self.tools, self.headers = self.root / "tools", self.root / "include"
        self.tools.mkdir()
        self.headers.mkdir()
        self.clang = self.tools / "clang"
        self.wrap(self.clang)
        # Headers of the system are read below it, so that a new one in this folder comes first.
        environment = patch.dict(os.environ, {"PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}", "C_INCLUDE_PATH": str(self.headers)})
        environment.start()
        self.addCleanup(environment.stop)

    def wrap(self, path, extra="", real=shutil.which("clang")):
        path.write_text(f'#!/bin/sh\n{extra}\nexec "{real}" "$@"\n')
        path.chmod(0o755)

    def test_every_target_can_be_current(self):
        for words in ([], ["--release"], ["--target", "wasm"], ["--target", "both"], ["--emit", "c"], ["--native-artifact", "exe"]):
            with self.subTest(words=words):
                self.settle(*words)
                self.assert_builds("--cache", "verify", *words)

    def test_the_c_compiler_is_an_input(self):
        self.assert_changes(lambda: self.wrap(self.clang, "# another"))
        # What it would do is asked as well: this one reads a file that nobody knows of.
        flags = self.root / "flags"
        flags.write_text("")
        self.wrap(self.clang, f'set -- $(cat "{flags}") "$@"')
        self.assert_changes(lambda: flags.write_text("-DNEW=1 -fno-builtin"))

    def test_a_tool_that_comes_first_on_the_path_is_an_input(self):
        first = self.root / "first"
        first.mkdir()
        with patch.dict(os.environ, {"PATH": f"{first}{os.pathsep}{os.environ['PATH']}"}):
            self.assert_changes(lambda: self.wrap(first / "clang"))
            if shutil.which("ld.lld"): self.assert_changes(lambda: self.wrap(first / "ld.lld", real=shutil.which("ld.lld")))

    def test_headers_are_inputs(self):
        header = self.headers / "time.h"
        self.assert_changes(lambda: header.write_text("#include_next <time.h>\n"))
        self.assert_changes(lambda: header.write_text("#include_next <time.h>\n#define NEW 1\n"))
        self.assert_changes(header.unlink)
        # The stack watch alone includes this one, so the scan of the common header does not list it.
        self.assert_changes(lambda: (self.headers / "ucontext.h").write_text("#include_next <ucontext.h>\n"))
        (self.headers / "sys").mkdir()
        self.assert_changes(lambda: (self.headers / "sys" / "stat.h").write_text("#include_next <sys/stat.h>\n"))

    def test_a_header_that_another_one_tests_for_is_an_input(self):
        later = self.root / "later"
        (self.headers / "opt").mkdir()
        (later / "opt").mkdir(parents=True)
        with patch.dict(os.environ, {"C_INCLUDE_PATH": f"{self.headers}:{later}"}):
            for test in ("__has_include(<opt/new.h>)", '__has_include ( "opt/new.h" )', "__has_include_next(<opt/new.h>)", "__has_\\\ninclude(<opt/new.h>)"):
                with self.subTest(test):
                    (self.headers / "time.h").write_text(f"#include_next <time.h>\n#if {test}\n#define NEW 1\n#endif\n")
                    new = later / "opt" / "new.h"
                    self.assert_changes(lambda: new.write_text(""))
                    # It is there, and now another one comes first.
                    first = self.headers / "opt" / "new.h"
                    self.assert_changes(lambda: first.write_text(""))
                    new.unlink()
                    first.unlink()

    def test_a_test_for_an_unknown_header_leaves_no_receipt(self):
        for text in ("#define NAME <opt/new.h>\n#if __has_include(NAME)\n#endif\n", "#define HAS __has_include\n#if HAS(<opt/new.h>)\n#endif\n"):
            (self.headers / "time.h").write_text("#include_next <time.h>\n" + text)
            for _ in range(2):
                time.sleep(2 * AGE)
                self.assert_builds()

    def test_a_relative_include_folder_leaves_no_receipt(self):
        with patch.dict(os.environ, {"CPATH": "headers"}):
            for _ in range(2):
                time.sleep(2 * AGE)
                self.assert_builds()

    def test_libraries_of_the_link_are_inputs(self):
        folder = self.root / "libraries"
        folder.mkdir()
        (folder / "libm.so").write_text("/* GNU ld script */ INPUT ( -lc )\n")
        with patch.dict(os.environ, {"LIBRARY_PATH": str(folder)}):
            self.assert_changes(lambda: (folder / "libm.so").write_text("/* another */ INPUT ( -lc )\n"))

    def test_a_tool_that_changed_during_the_build_leaves_no_receipt(self):
        real = build_receipt.Tools.state
        def late(tools):
            self.wrap(self.clang, "# changed after it ran")
            return real(tools)
        time.sleep(2 * AGE)
        with patch.object(build_receipt.Tools, "state", late): self.assert_builds()
        self.assert_builds()

    def test_objects_of_a_build_without_receipts_do_not_prevent_one(self):
        self.assert_builds("--cache", "off")
        self.settle()

    def test_removing_the_objects_asks_for_a_clean_build(self):
        self.assert_changes(lambda: shutil.rmtree(self.output / ".native-cache"))

    def test_a_wasm_module_from_the_cache_may_be_executed_like_a_new_one(self):
        self.main.write_text('export extern "C" fn add(a: i32, b: i32) -> i32 { return a + b }\n')
        words, module = ["--target", "wasm", "--profile", "freestanding"], self.output / "module.wasm"
        self.settle(*words)
        self.assert_builds("--cache", "off", *words)
        reused = module.stat().st_mode
        shutil.rmtree(self.output)
        self.assert_builds(*words)
        self.assertEqual(module.stat().st_mode, reused)
        module.unlink()
        self.assert_builds(*words)
        self.assertEqual(module.stat().st_mode, reused)
        self.assert_builds("--cache", "verify", *words)

    def test_a_program_that_lost_its_mode_is_linked_again(self):
        program = self.output / "program"
        self.settle()
        mode = program.stat().st_mode
        program.chmod(0o644)
        self.assert_builds()
        self.assertEqual(program.stat().st_mode, mode)

    def test_verify_uses_no_object_of_an_earlier_build(self):
        shared = self.root / "shared"
        with patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": str(shared)}):
            self.settle()
            for words, reused in ((["--release"], False), ([], True), (["--cache", "verify"], False)):
                self.assert_builds(*words)
                units = json.loads((self.output / ".native-cache/build.json").read_text())["units"]
                self.assertEqual(any(unit["reused"] for unit in units), reused, words)

    def test_an_archiver_that_comes_first_on_the_path_is_an_input(self):
        self.main.write_text('export extern "C" fn add(a: i32, b: i32) -> i32 { return a + b }\n')
        self.assert_changes(lambda: self.wrap(self.tools / "llvm-ar", real=shutil.which("llvm-ar") or shutil.which("ar")), "--native-artifact", "static")

    @unittest.skipUnless(symlinks(), "links required")
    def test_a_link_to_another_compiler_is_an_input(self):
        for name in ("old", "new"): self.wrap(self.root / name)
        self.clang.unlink()
        self.clang.symlink_to("../old")
        def turn():
            self.clang.unlink()
            self.clang.symlink_to("../new")
        self.assert_changes(turn)

    def test_a_file_named_in_a_linker_option_is_an_input(self):
        names = self.root / "linker" / "names"  # a new output folder beside it would change its folder
        names.parent.mkdir()
        names.write_text("{ main; };\n")
        self.wrap(self.clang, f'set -- -Wno-unused-command-line-argument "-Wl,--dynamic-list={names}" "$@"')
        self.assert_changes(lambda: names.write_text("{ other; };\n"))
        # More options in a file: what these name is not known here.
        names.write_text("--as-needed\n")
        self.wrap(self.clang, f'set -- -Wno-unused-command-line-argument "-Wl,@{names}" "$@"')
        for _ in range(2):
            time.sleep(2 * AGE)
            self.assert_builds()

    def test_a_header_of_the_stack_watch_makes_its_object_again(self):
        header = self.headers / "ucontext.h"
        header.write_text("#include_next <ucontext.h>\n")
        self.settle()
        header.write_text("#include_next <ucontext.h>\n#define NEW 1\n")
        self.assert_builds()
        units = json.loads((self.output / ".native-cache/build.json").read_text())["units"]
        self.assertIn("stack watch", [unit["module"] for unit in units if not unit["reused"]])


class TwoBuildsTests(Receipts):
    """The steps of two builds into one folder, in the orders that a second process can give them."""

    def recorder(self):
        folders = ExitStack()
        self.addCleanup(folders.close)
        # The options of a real command: request() names some.
        args = crank.command_parser("build")[0].parse_args(["build", str(self.main), *self.options, "--cache", "on", "-o", str(self.output)])
        recorder = build_receipt.recorder_for(args, folders, vars(args).pop("cache"))
        with patch.object(recorder, "_current", return_value=None): recorder.repeat()
        return recorder

    def finish(self, recorder):
        file = self.output / "module.c"
        file.write_text("")
        recorder._note(self.main)
        recorder.finish(self.output, [file], {str(self.main): MAIN}, tools=False, facts=False)
        recorder.close()
        return build_receipt.read(self.output / build_receipt.RECEIPT) if (self.output / build_receipt.RECEIPT).exists() else None

    def test_one_build_alone_leaves_a_receipt(self):
        first = self.recorder()
        first.begin(self.output)
        self.assertIsNotNone(self.finish(first))
        second = self.recorder()
        second.begin(self.output)
        self.assertIsNotNone(self.finish(second))

    def test_no_build_that_overlapped_leaves_one(self):
        for order in ((0, 1), (1, 0)):
            both = [self.recorder(), self.recorder()]
            for one in both: one.begin(self.output)
            for number in order: self.assertIsNone(self.finish(both[number]), order)

    def test_a_third_build_sees_one_that_still_runs(self):
        first, second, third = self.recorder(), self.recorder(), self.recorder()
        first.begin(self.output)
        second.begin(self.output)
        self.assertIsNone(self.finish(first))
        third.begin(self.output)
        os.close(second.held)  # killed: its lock goes, and it says nothing
        second.held = second.token = None
        self.assertIsNone(self.finish(third))

    def test_a_build_with_the_cache_off_is_seen_by_the_others(self):
        from crank_lang.backends.shared.build_files import without_receipt
        for beside in (True, False):
            first = self.recorder()
            if beside: first.begin(self.output)
            with without_receipt(self.output, False):
                if not beside: first.begin(self.output)
                self.assertIsNone(self.finish(first))
        third = self.recorder()
        third.begin(self.output)
        with without_receipt(self.output, False): pass  # it came and went
        self.assertIsNone(self.finish(third))

    def test_a_build_between_the_two_locks_is_seen_by_both(self):
        first, second = self.recorder(), self.recorder()
        import fcntl
        real = fcntl.flock
        def between(handle, how):
            if how == fcntl.LOCK_SH and second.held is None:
                real(handle, fcntl.LOCK_UN)
                second.begin(self.output)
            return real(handle, how)
        with patch.object(fcntl, "flock", between): first.begin(self.output)
        self.assertIsNone(self.finish(first))
        self.assertIsNone(self.finish(second))

    def test_two_processes_leave_a_program_that_is_current_or_no_receipt(self):
        other = self.root / "other.crk"
        other.write_text("fn main() -> i32 { return 7 }\n")
        def start(file): return subprocess.Popen([sys.executable, str(ROOT / "crank"), "build", str(file), *self.options, "--cache", "on", "-o", str(self.output)],
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(3):
            for process in [start(self.main), start(other)]: self.assertEqual(process.wait(), 0)
            for file in (self.main, other):
                compiled, status, _, errors = self.crank("--cache", "verify", file=file)
                self.assertEqual((compiled, status), (True, 0), errors)


class OwnFolderTests(Receipts):
    def test_a_build_without_a_folder_is_current_too(self):
        from crank_lang.tooling import run_folders
        with patch.object(run_folders, "OUTPUTS", self.root / "outputs"), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            words = ["build", str(self.main), "--cache", "on", *self.options]
            with patch.object(modules, "_compile_path_owned", wraps=modules._compile_path_owned) as compiled:
                counts = []
                for _ in range(2):
                    self.assertEqual(crank.main(list(words)), 0)
                    counts.append(compiled.call_count)
            self.assertEqual(counts[0], counts[1])


if __name__ == "__main__":
    unittest.main()
