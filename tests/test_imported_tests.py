"""Only the root file's tests are compiled, run and checked; an imported module's are not."""
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import command
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

TOOLS = unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")

LIBRARY = """module lib

export fn double(n: i32) -> i32 { return n * 2 }
fn unused(comptime T: Type, value: T) -> T { return value }
%s
"""
GOOD_TEST = 'test "doubles" { assert_equal(double(2), 4) }\n'
TEST_WITH_GENERIC = 'test "generic" { assert_equal(unused(i32, 7), 7) }\n'
TYPE_ERROR_TEST = 'test "broken" { let x: bool = 1 }\n'
SYNTAX_ERROR_TEST = 'test "broken" { let = }\n'
MAIN = """module main

import "project:lib"

test "root only" { assert_equal(lib.double(1), 2) }

fn main() { print(lib.double(21)) }
"""


def crank(*args):
    run = command([sys.executable, ROOT / "crank", *args], timeout=180)
    return run.returncode, run.stdout.decode(), run.stderr.decode()


class Project:
    def __init__(self, case, library_tests, main=MAIN):
        self.case = case
        self.folder = Path(tempfile.mkdtemp())
        case.addCleanup(shutil.rmtree, self.folder, True)
        self.library = self.folder / "lib.crk"
        self.main = self.folder / "main.crk"
        self.main.write_text(main)
        self.set_library_tests(library_tests)

    def set_library_tests(self, text):
        self.library.write_text(LIBRARY % text)

    def lowered(self, path=None, include_tests=False):
        _, checker, diagnostics, _ = compile_path(path or self.main)
        self.case.assertEqual([d.code for d in diagnostics], [])
        checker.include_tests = include_tests
        return lower(checker)

    def codes(self, path):
        return [d.code for d in compile_path(path)[2]]


class ImportedTestsTests(unittest.TestCase):
    def test_an_imported_test_adds_no_function_or_specialisation(self):
        plain = Project(self, "")
        with_test = Project(self, TEST_WITH_GENERIC)
        for include_tests in (False, True):
            names = [sorted(p.lowered(include_tests=include_tests).functions) for p in (plain, with_test)]
            names[0] = [n for n in names[0] if not n.startswith("__test_")]
            names[1] = [n for n in names[1] if not n.startswith("__test_")]
            self.assertEqual(names[0], names[1])
        ir = with_test.lowered(include_tests=True)
        self.assertEqual(len(ir.tests), 1)
        self.assertEqual(ir.tests[0].attrs["test_name"], "root only")

    def test_a_root_build_carries_no_tests_of_its_own(self):
        project = Project(self, GOOD_TEST)
        self.assertEqual(project.lowered(include_tests=False).tests, [])
        self.assertEqual(len(project.lowered(include_tests=True).tests), 1)

    def test_a_root_build_carries_no_reporter_of_a_test_with_try(self):
        library = ('error Bad { Odd }\nfn half(n: i32) -> Bad!i32 { if n % 2 == 1 { fail Bad.Odd } return n / 2 }\n')
        with_try = Project(self, library + 'test "halves" { assert_equal(try half(4), 2) }\n')
        without = Project(self, library)
        names = [sorted(p.lowered(p.library, include_tests=False).functions) for p in (with_try, without)]
        self.assertEqual(*names)
        tested = with_try.lowered(with_try.library, include_tests=True)
        self.assertTrue([name for name in tested.functions if name.startswith("__test_failed")])

    def test_the_library_as_root_keeps_its_tests(self):
        project = Project(self, GOOD_TEST + TEST_WITH_GENERIC)
        ir = project.lowered(project.library, include_tests=True)
        self.assertEqual([t.attrs["test_name"] for t in ir.tests], ["doubles", "generic"])

    def test_a_type_error_in_an_imported_test_is_reported_only_for_its_own_root(self):
        project = Project(self, TYPE_ERROR_TEST)
        self.assertEqual(project.codes(project.main), [])
        self.assertNotEqual(project.codes(project.library), [])
        status, _, _ = crank("check", project.main)
        self.assertEqual(status, 0)
        status, _, _ = crank("check", project.library)
        self.assertNotEqual(status, 0)

    def test_a_syntax_error_in_an_imported_test_is_still_reported(self):
        project = Project(self, SYNTAX_ERROR_TEST)
        status, _, _ = crank("check", project.main)
        self.assertNotEqual(status, 0)
        status, _, _ = crank("check", project.library)
        self.assertNotEqual(status, 0)

    def test_the_root_test_runs_and_the_imported_one_does_not(self):
        project = Project(self, 'test "never" { assert(false) }\n')
        status, out, _ = crank("test", project.main)
        self.assertEqual(status, 0)
        self.assertIn("PASS root only", out)
        self.assertNotIn("never", out)
        status, out, _ = crank("test", project.library)
        self.assertNotEqual(status, 0)
        self.assertIn("never", out)

    @TOOLS
    def test_every_backend_builds_the_same_program_with_or_without_imported_tests(self):
        project = Project(self, "")  # one folder: the C source embeds source paths
        digests = []
        for tests in ("", TEST_WITH_GENERIC):
            project.set_library_tests(tests)
            out = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, out, True)
            checker = compile_path(project.main)[1]
            checker.include_tests = False
            checker.program_only = True
            build(checker, out / "clang", target="both")
            checker = compile_path(project.main)[1]
            checker.include_tests = False
            checker.program_only = True
            build_direct(checker, out / "direct")
            digests.append({
                name: hashlib.sha256((out / name).read_bytes()).hexdigest()
                for name in ("clang/module.c", "direct/module.wasm")})
            # Clang embeds the output folder in module.wasm, so compare its length.
            digests[-1]["clang/module.wasm size"] = (out / "clang/module.wasm").stat().st_size
        self.assertEqual(digests[0], digests[1])

    def test_a_build_that_compiles_the_float_formatter_has_no_tests(self):
        # Direct Wasm checks such a program twice, the second time with core/format_float.
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text('fn main() { print(1.5) }\ntest "left out" { print("never") }\n')
            status, out, err = crank("build", source, "--target", "wasm", "--wasm-backend", "direct", "-o", temporary)
            self.assertEqual(status, 0, out + err)
            self.assertNotIn("__test_", (Path(temporary) / "module.json").read_text())
            self.assertNotIn(b"never", (Path(temporary) / "module.wasm").read_bytes())

    @TOOLS
    def test_crank_test_runs_the_root_tests_on_four_backends(self):
        project = Project(self, 'test "never" { assert(false) }\n')
        status, out, _ = crank("test", "--backend", "all", project.main)
        self.assertEqual(status, 0, out)
        self.assertNotIn("never", out)

    @TOOLS
    def test_crank_build_leaves_the_root_tests_out(self):
        project = Project(self, GOOD_TEST)
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        status, _, err = crank("build", "-o", out, project.main)
        self.assertEqual(status, 0, err)
        self.assertNotIn(b"root only", (out / host_target().program_name).read_bytes())
        self.assertNotIn(b"root only", (out / "module.wasm").read_bytes())


class CacheTests(unittest.TestCase):
    def test_a_session_serves_the_current_role_of_a_test_block(self):
        project = Project(self, GOOD_TEST)
        script = project.folder / "client.py"
        script.write_text(f'''
from pathlib import Path
from crank_lang.incremental.semantic_session import SemanticSession
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
main, library = Path({str(project.main)!r}), Path({str(project.library)!r})
session = SemanticSession(max_entries=4)

def fresh(path):
    _, checker, diagnostics, _ = compile_path(path)
    assert not diagnostics
    return lower(checker)

def names(ir):
    return sorted(ir.functions), [t.attrs["test_name"] for t in ir.tests]

for _ in range(2):
    for path in (main, library):
        assert names(session.compile(path)) == names(fresh(path)), path
assert names(session.compile(main))[1] == ["root only"]
assert names(session.compile(library))[1] == ["doubles"]
library.write_text(library.read_text() + {TEST_WITH_GENERIC!r})
assert names(session.compile(main)) == names(fresh(main))
assert names(session.compile(library))[1] == ["doubles", "generic"]
assert names(session.compile(main))[1] == ["root only"]
''')
        run = command([sys.executable, "-I", "-S", ROOT / "crank_lang/incremental/compiler_bootstrap.py", script], timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout.decode() + run.stderr.decode())


if __name__ == "__main__":
    unittest.main()
