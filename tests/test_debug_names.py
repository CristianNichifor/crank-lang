"""A debug build shows a debugger the names and values of the source, and changes no other C."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build, macro_words, source_spellings
from crank_lang.backends.c.native_build import ELF, host_target
from crank_lang.frontend.modules import compile_path

ADAPTER = Path(__file__).resolve().parents[1] / "tools/crank-gdb.py"
DUMP = shutil.which("llvm-dwarfdump") or shutil.which("llvm-dwarfdump-22")
HARD = ("stdin", "linux", "unix", "NULL", "main", "int", "stdout", "EOF", "double", "memcpy", "size_t", "printf", "typeof", "bool_")

# main names a module symbol only in the root module, so a dependency holds these locals.
DEP = "export fn clash(errno: i32) -> i32 {\n" + "".join(
    f"    let {name} = {before} + 1\n" for before, name in zip(("errno", *HARD), HARD)) + f"    print({', '.join(HARD)})\n    return {HARD[-1]}\n}}\n"
PROGRAM = """import "base:mem"
import "core:option"
import dep.{clash}
type Held { items: Buffer(i32), name: str, live: bool }
enum Shape { Wide(f64), Nothing }
fn look(held: ref Held, step: i32) -> i32 {
    let count = step
    for i in 0..1 {
        let count = held.items[0] + step
        print(count)
    }
    print(count)
    return count
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    mut data = try buffer(i32, mut heap, 2)
    data[0] = 40
    let shape = Shape.Wide(2.5)
    let some = option.Option(i32).Some(4)
    let sizes = [2]i32 { 1, 2 }
    let held = Held { items: move data, name: "edge", live: true }
    print(look(ref held, 2), clash(1), sizes[0])
    let late = held.items.len
    print(late)
}
"""


class SpellingTests(unittest.TestCase):
    def spell(self, text, macros="", **names):
        bindings = [dict(name=name, c_name=c_name) for c_name, name in names.items()]
        return source_spellings(text, bindings, macro_words(macros))

    def test_a_hidden_outer_name_keeps_its_c_name_only_where_it_is_still_used(self):
        names = dict(u_x_1="x", u_x_2="x")
        self.assertEqual(self.spell("f(void) { int u_x_1 = 1; { int u_x_2 = 2; } g(u_x_1); }", **names), names)
        for text in ("f(void) { int u_x_1 = 1; { int u_x_2 = 2; drop(u_x_1); } }",
                     "f(void) { int u_x_1 = 1; { int u_x_2 = u_x_1; } }",
                     "f(void) { int u_x_1 = 1; int u_x_2 = 2; }",
                     "f(int u_x_1) { int u_x_2 = 2; }"):
            with self.subTest(text=text):
                self.assertEqual(self.spell(text, **names), {"u_x_2": "x"})
        siblings = 'f(void) { { int u_x_1 = 1; g("}{", u_x_1); } { int u_x_2 = 2; } }'
        self.assertEqual(self.spell(siblings, **names), names)

    def test_a_name_that_the_c_text_uses_is_not_taken(self):
        text = "f(void) { int u_a_1 = 1; T u_b_2 = {.a=u_a_1}; G(u_b_2.b); }"
        names = dict(u_a_1="a", u_b_2="b")
        self.assertEqual(self.spell(text, **names), names)
        # G expands to a use of its own b, not of its parameter a.
        self.assertEqual(self.spell(text, "#define G(a) H(a)\n#define H(x) \\\n  (x + b)\n", **names), {"u_a_1": "a"})
        self.assertEqual(self.spell("f(void) { int u_a_1 = a(); }", u_a_1="a"), {})
        for name in ("int", "bool", "_x", "__func__", "uni_trap", "u_a_1", "é"):
            self.assertEqual(self.spell("f(void) { int u_a_1 = 1; }", u_a_1=name), {})


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class DebugNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name).resolve()
        (cls.root / "main.crk").write_text(PROGRAM)
        (cls.root / "dep.crk").write_text(DEP)
        cls.debug = cls.build("debug", target="both")

    @classmethod
    def build(cls, name, **options):
        _, checker, diagnostics, _ = compile_path(cls.root / "main.crk")
        if diagnostics: raise AssertionError(diagnostics)
        build(checker, cls.root / name, **options)
        return cls.root / name

    def gdb(self, *commands, adapter=False):
        done = subprocess.run(["gdb", "-nx", "-batch", *(["-x", ADAPTER] if adapter else []),
                               *(part for command in ("set debuginfod enabled off", *commands) for part in ("-ex", command)),
                               self.debug / "program"], capture_output=True, text=True, timeout=120)
        if "ptrace" in done.stderr: self.skipTest("this machine does not let gdb start a program")
        if adapter and "Python scripting is not supported" in done.stderr: self.skipTest("GDB lacks Python scripting")
        self.assertNotIn("Python Exception", done.stdout + done.stderr)
        return done.stdout

    def test_names_of_c_keep_the_program_right(self):
        run = subprocess.run([self.debug / host_target().program_name], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.stdout.split(), ["42", "2", *map(str, range(2, 16)), "2", "15", "1", "2"], run.stderr)

    def test_only_debug_builds_rename(self):
        names = r"UNI_HIDDEN|#define (?:u|arg)_"
        self.assertRegex((self.debug / "module.c").read_text(), names)
        for name, options in (("release", {"optimize": True}), ("c", {"emit": "c"}), ("silent", {"trap_reports": False})):
            with self.subTest(name=name):
                self.assertNotRegex((self.build(name, target="native", **options) / "module.c").read_text(), names)

    @unittest.skipUnless(DUMP and host_target() == ELF, "llvm-dwarfdump on ELF required")
    def test_debug_data_names_the_source_and_no_temporary(self):
        table = subprocess.run([DUMP, "--debug-info", self.debug / "program"], check=True,
                               capture_output=True, text=True, timeout=60).stdout
        names = set(re.findall(r'DW_TAG_(?:variable|formal_parameter)\n(?:.*\n)*?.*DW_AT_name\t\("(.*)"\)', table))
        self.assertLessEqual({"held", "step", "count", "shape", "late", "linux", "memcpy"}, names)
        self.assertEqual({name for name in names if re.fullmatch(r"u_v_\d+", name)}, set())

    @unittest.skipUnless(shutil.which("gdb") and host_target() == ELF, "GDB on ELF required")
    def test_plain_gdb_shows_source_names(self):
        shown = self.gdb("break main.crk:10", "run", "info locals", "print count", "print *held", "up", "print shape.tag")
        self.assertIn("\n$1 = 42\n", shown)
        self.assertIn("\ni = 0\n", shown)
        self.assertRegex(shown, r"\ncount = 42\n(?:.*\n)*count = 2\n")
        self.assertRegex(shown, r'\$2 = .*"edge", len = 4}')
        self.assertIn("$3 = 1", shown)
        self.assertNotIn("u_v_", shown)

    @unittest.skipUnless(shutil.which("gdb") and host_target() == ELF, "GDB on ELF required")
    def test_the_adapter_shows_values(self):
        shown = self.gdb("break main.crk:10", "break dep.crk:16", "run", "crank-locals", "print held", "backtrace 2",
                         "up", "print sizes", "print shape", "print some", "print data", "crank-locals",
                         "continue", "crank-locals", adapter=True)
        held = '{ items: [40, 0], name: "edge", live: true }'
        self.assertIn(f"held = {held}\nstep = 2\ni = 0\ncount = 42\n", shown)
        self.assertIn(f"$1 = {held}\n", shown)
        self.assertRegex(shown, r"#0  look \(held=\{.*\}, step=2\) at .*main\.crk:10\n#1 .* in main \(\) at .*main\.crk:23\n")
        self.assertIn("$2 = [1, 2]\n$3 = Wide(2.5)\n$4 = Some(4)\n$5 = []\n", shown)
        self.assertNotIn("late = ", shown)  # it has not run
        self.assertIn("errno = 1\n" + "".join(f"{name} = {value}\n" for value, name in enumerate(HARD, 2)), shown)


if __name__ == "__main__":
    unittest.main()
