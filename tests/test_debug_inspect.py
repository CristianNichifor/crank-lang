"""Read-only expression inspection from concrete IR and a stopped native process."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import ELF, host_target
from crank_lang.debug_inspect import describe_types, inspect_value
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "tools/crank-gdb.py"

PROGRAM = """import "core:option"
import "base:mem"
type Point { x: i32, good: bool }
enum Link { At(Id(Point)), Absent }
error Bad { Lost = "lost" }
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let data = try buffer.reserve(i32, mut heap, 5)
    let point = Point { x: 7, good: true }
    let item = option.Option(Point).Some(point)
    let err = Bad.Lost
    let cancel = task.never_cancelled()
    print(point.x, error_name(err), data.len)
}
"""


class InspectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        source = cls.root / "main.crk"
        source.write_text(PROGRAM)
        _, cls.checker, diagnostics, _ = compile_path(source)
        if diagnostics:
            raise AssertionError(diagnostics)
        cls.types = json.loads(json.dumps(describe_types(lower(cls.checker))))

    def show(self, ty, value, expression="local"):
        return inspect_value(expression, {"local": (ty, value)}.__getitem__, self.types)

    def test_only_the_active_payload_is_read(self):
        option = next(key for key, info in self.types.items() if info["name"] == "Option(Point)")
        self.assertEqual(self.show(option, {"tag": 1}), "Option(Point) = None")
        self.assertEqual(self.show("Bad!Point", {"failed": 1}), "Bad!Point = Bad.Lost")
        point = {"f_x": 2, "f_good": 0}
        self.assertEqual(self.show("Bad!Point", {"failed": 0, "value": point}),
                         "Bad!Point = { x: 2, good: false }")
        for tag in (0, 3):
            with self.assertRaisesRegex(ValueError, "invalid tag"):
                self.show(option, {"tag": tag})

    def test_niche_enum_uses_the_id_word(self):
        self.assertEqual(self.show("Link", {"payload": {"v_1": 0}}), "Link = At(0)")
        self.assertEqual(self.show("Link", {"payload": {"v_1": 0xffffffff}}), "Link = Absent")

    def test_optimized_out_and_opaque_values(self):
        self.assertEqual(self.show("Point", None, "local.x"), "i32 = <optimized out>")
        self.assertEqual(self.show("Point", {"f_x": None, "f_good": 1}),
                         "Point = { x: <optimized out>, good: true }")
        self.assertEqual(self.show("Host", object()), "Host = <opaque>")
        self.assertEqual(self.show("Buffer(i32)", {"capacity": 9}, "local.capacity"), "usize = 9")
        for field in ("data", "f_x", "unknown"):
            with self.assertRaisesRegex(ValueError, "no field"):
                self.show("Buffer(i32)", {}, "local." + field)

    def test_task_state_does_not_read_the_clock(self):
        self.assertEqual(self.show("task.Cancel", 1), "task.Cancel = cancelled")
        self.assertEqual(self.show("task.Cancel", 105), "task.Cancel = deadline armed")
        self.assertEqual(self.show("task.Executor", 0), "task.Executor = sequential")

    def test_reject_effects_before_lookup(self):
        for expr in ("main()", "host.files.open()", "local.x = 2", "local[0]", "*ptr",
                     "call f", "x; run", "local..x", "x\ncontinue", "$pc"):
            with self.subTest(expr=expr), self.assertRaisesRegex(ValueError, "field path"):
                inspect_value(expr, self.fail, self.types)

    @unittest.skipUnless(shutil.which("gdb") and shutil.which("clang") and host_target() == ELF,
                         "GDB and Clang on ELF required")
    def test_inspect_paused_frame(self):
        output = self.root / "out"
        build(self.checker, output, target="native")
        line = next(i for i, s in enumerate(PROGRAM.splitlines(), 1) if "print(" in s)
        commands = ["set debuginfod enabled off", f"break main.crk:{line}",
                    "run", "set may-call-functions off", "crank-print point", "crank-print point.x",
                    "crank-print item", "crank-print err", "crank-print cancel", "crank-print data",
                    "crank-print point.x", "continue"]
        args = [part for command in commands for part in ("-ex", command)]
        done = subprocess.run(["gdb", "-nx", "-batch", "-x", ADAPTER, *args, output / "program"],
                              capture_output=True, text=True, timeout=120)
        if "ptrace" in done.stderr:
            self.skipTest("GDB cannot start the process")
        if "Python scripting is not supported" in done.stderr:
            self.skipTest("GDB lacks Python scripting")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count("i32 = 7"), 2, done.stdout + done.stderr)
        for expected in ("Point = { x: 7, good: true }", "Option(Point) = Some({ x: 7, good: true })",
                         "Bad = Lost", "task.Cancel = running", "Buffer(i32) = { len: 0, capacity: 5 }"):
            self.assertIn(expected, done.stdout)
