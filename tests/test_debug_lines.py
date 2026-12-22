"""Debug builds map C to source lines for a debugger; other C holds no #line."""
import codecs
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build, c_string
from crank_lang.backends.c.native_build import ELF, host_target
from crank_lang.backends.shared.backend_ops import report_path
from crank_lang.frontend.modules import ModuleLoader, compile_path

DUMP = shutil.which("llvm-dwarfdump") or shutil.which("llvm-dwarfdump-22")

PROGRAM = """import "base:mem"
import dep.{pick}
type Held { items: Buffer(i32) }
fn main() -> mem.Error!void { mut heap = system_allocator()
    let values = [3]i32 { 1, 2, 3 }
    for i in 0..2 {
        let held = Held { items: try buffer(i32, mut heap, 4) }
        print(held.items.len, pick(values,
                                   i * 2))
    }
    print("end")
}
"""
DEP = """export fn pick(values: [3]i32, index: usize) -> i32 {
    let doubled = index * 2
    return values[doubled]
}
"""


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class DebugLineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.main, self.dep = self.root / "main.crk", self.root / "dep.crk"
        self.main.write_text(PROGRAM)
        self.dep.write_text(DEP)

    def build(self, name="out", target="native", **options):
        _, checker, diagnostics, _ = compile_path(self.main)
        self.assertEqual(diagnostics, [])
        build(checker, self.root / name, target=target, **options)
        return self.root / name

    def places(self, text):
        """(file name, line, C line) for each line of text that a #line places."""
        place, found = None, []
        for line in text.splitlines():
            if directive := re.fullmatch(r'#line (\d+)(?: "(.*)")?', line):
                # c_string writes each Windows path separator as octal 134.
                name = (Path(codecs.escape_decode(directive[2].encode())[0].decode()).name
                        if directive[2] else place[0])
                place = name, int(directive[1])
            elif place is not None:
                found.append((*place, line.strip()))
                place = place[0], place[1] + 1
        return found

    def test_each_c_line_names_the_statement_it_comes_from(self):
        text = (self.build() / "module.c").read_text()
        self.assertNotIn("\0", text)
        places = self.places(text)
        def lines(pattern): return [(file, line) for file, line, c in places if re.search(pattern, c)]
        self.assertEqual(lines(r"= uni_index\("), [("dep.crk", 3)])
        self.assertEqual(lines(r"^(?!static).*= u_function_dep_pick_\w+\("), [("main.crk", 8)])
        self.assertEqual(lines(r"uni_checked_usize_mul.*main.crk:9:"), [("main.crk", 9)])  # an argument on a line of its own
        self.assertEqual(lines(r'"end"'), [("main.crk", 11)])
        self.assertEqual({file for file, line in lines(r"^int (uni_run|main)\(")}, {"generated.c"})

    def test_a_buffer_passed_as_two_words_stays_in_its_function(self):
        self.main.write_text('import "base:mem"\nfn first(data: ref Buffer(i32)) -> i32 {\n    return data[0]\n}\n'
                             'fn main() -> mem.Error!void {\n    mut heap = system_allocator()\n    mut data = try buffer(i32, mut heap, 1)\n    print(first(ref data))\n}\n')
        places = self.places((self.build() / "module.c").read_text())
        self.assertEqual([(file, line) for file, line, c in places if c.startswith("const") and ".data=data_data" in c], [("main.crk", 2)])

    def long_path_build(self, target):
        # A virtual source avoids depending on platform path-length limits.
        directory = self.root / "source-path-prefix" / Path(*["d" * 90] * 8)
        entry = directory / "main.crk"
        loader = ModuleLoader()
        loader.inline_sources[entry] = "fn main() -> i32 {\n    let x: i32 = 6\n    return x + 1\n}\n"
        _, checker, diagnostics, _ = loader.load(entry)
        self.assertEqual(diagnostics, [])
        out = self.root / target
        build(checker, out, target=target)
        return out, str(entry)

    def check_source_directory(self, artifact):
        table = subprocess.run([DUMP, "--debug-line", artifact], check=True,
                               capture_output=True, text=True, timeout=30).stdout
        self.assertIn("source-path-prefix", table)

    def test_native_debug_file_names_survive_the_trap_path_limit(self):
        out, path = self.long_path_build("native")
        text = (out / "module.c").read_text()
        self.assertIn(f'#line 1 {c_string(path)}', text)
        self.assertNotEqual(path, report_path(path))
        self.assertIn('UNI_AT(' + c_string(report_path(path) + ':3:14') + ')', text)
        program = out / host_target().program_name
        if DUMP and host_target() == ELF:
            self.check_source_directory(program)
        run = subprocess.run([program], capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 7, run.stderr)

    @unittest.skipUnless(DUMP, "llvm-dwarfdump required")
    def test_clang_wasm_line_table_preserves_the_full_source_directory(self):
        out, _ = self.long_path_build("wasm")
        self.check_source_directory(out / "module.wasm")
        if shutil.which("node"):
            runner = Path(__file__).resolve().parents[1] / "runtime/js/wasm-call.mjs"
            run = subprocess.run(["node", runner, out], capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 7, run.stderr)

    def test_only_debug_builds_have_line_directives(self):
        for name, options in (("release", {"optimize": True}), ("c", {"emit": "c"}), ("silent", {"trap_reports": False})):
            with self.subTest(name=name):
                self.assertNotRegex((self.build(name, **options) / "module.c").read_text(), r"#line|\0")

    def test_moved_lines_compile_only_their_module(self):
        def units(): return {unit["module"]: unit["reused"] for unit in json.loads((self.build() / ".native-cache/build.json").read_text())["units"]}
        units()
        for changed in (self.dep, self.main):
            with self.subTest(changed=changed.name):
                changed.write_text("\n" + changed.read_text())
                self.assertEqual([name for name, reused in units().items() if not reused], [f"module:{changed}"])

    def test_debug_bindings_are_for_hosted_debug_builds(self):
        for target in ("native", "wasm"):
            out = self.build(target, target=target)
            data = json.loads((out / "module.ir.json").read_text())
            pick, = [f for f in data["c_debug"]["functions"].values() if f["file"] == "dep.crk"]
            self.assertEqual(pick["name"], "dep::pick")
            self.assertEqual([(b["name"], b["type"], b["parameter"]) for b in pick["bindings"]],
                             [("values", "[3]i32", True), ("index", "usize", True), ("doubled", "usize", False)])
        out = self.build("silent", trap_reports=False)
        self.assertNotIn("c_debug", json.loads((out / "module.ir.json").read_text()))

    @unittest.skipUnless(shutil.which("gdb") and host_target() == ELF, "GDB on ELF required")
    def test_source_names_step_and_inspect_caller(self):
        program = self.build() / "program"
        adapter = Path(__file__).resolve().parents[1] / "tools/crank-gdb.py"
        commands = ["set debuginfod enabled off", "set may-call-functions off",
                    "break dep.crk:2", "run", "crank-print doubled", "next", "crank-bt",
                    "crank-print index", "crank-print doubled", "frame 1", "crank-print held.items.len",
                    "crank-print pick()", "crank-bt"]
        done = subprocess.run(["gdb", "-nx", "-batch", "-x", adapter,
                               *(part for command in commands for part in ("-ex", command)), program],
                              capture_output=True, text=True, timeout=120)
        if "ptrace" in done.stderr:
            self.skipTest("this machine does not let gdb start a program")
        if "Python scripting is not supported" in done.stderr:
            self.skipTest("GDB lacks Python scripting")
        self.assertIn("No visible Crank binding named doubled", done.stderr)
        self.assertIn("expected a local name or field path", done.stderr)
        self.assertEqual(done.stdout.count("#0 dep::pick at dep.crk:3\n#1 main at main.crk:8"), 2, done.stdout)
        self.assertEqual(done.stdout.count("usize = 0"), 2)
        self.assertIn("usize = 4", done.stdout)

    @unittest.skipUnless(shutil.which("gdb"), "gdb required")
    def test_a_debugger_stops_at_a_source_line(self):
        program = self.build() / "program"
        done = subprocess.run(["gdb", "-nx", "-batch", "-ex", "set debuginfod enabled off", "-ex", "break dep.crk:3",
                               "-ex", "run", "-ex", "backtrace", program], capture_output=True, text=True, timeout=120)
        if "ptrace" in done.stderr: self.skipTest("this machine does not let gdb start a program")
        self.assertRegex(done.stdout, r"#0 .*dep\.crk:3\n#1 .*main\.crk:8\n")

    @unittest.skipUnless(DUMP, "llvm-dwarfdump required")
    def test_clang_wasm_has_the_source_lines(self):
        module = self.build(target="wasm") / "module.wasm"
        table = subprocess.run([DUMP, "--debug-line", module], check=True, capture_output=True, text=True).stdout
        names = re.findall(r'name: "(.*)"', table)
        self.assertLessEqual({"main.crk", "dep.crk"}, {Path(name).name for name in names})


if __name__ == "__main__":
    unittest.main()
