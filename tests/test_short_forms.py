"""Short spellings of existing syntax (docs/SYNTAX-ERGONOMICS.md): each emits the code of its long form."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from conformance import checked
from frontend import Fault
from modules import compile_path
from source_formatter import format_source

ROOT = Path(__file__).resolve().parent.parent


class ShortFormTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def diagnostics(self, source, extra=None):
        for name, text in (extra or {}).items(): (self.root / name).write_text(text)
        path = self.root / "main.crk"
        path.write_text(source)
        try: found = compile_path(path)[2]
        except Fault as fault: found = [fault.diagnostic]  # a syntax error
        return [(d.code, d.message, d.hint) for d in found]

    def emitted(self, source, label):
        """The Clang Wasm and native C, and the Direct Wasm module, of one program."""
        path = self.root / "main.crk"
        path.write_text(source)
        files = []
        for engine, artifact in (("clang", "module.c"), ("direct", "module.wasm")):
            out = self.root / f"{engine}-{label}"
            done = subprocess.run([sys.executable, "crank", "build", "--target", "wasm", "--wasm-backend", engine, "-o", out, path],
                                  capture_output=True, text=True, timeout=120, cwd=ROOT)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            files.append((out / artifact).read_bytes())
        return files

    def assert_same_code(self, short, long):
        self.assertNotEqual(short, long)
        self.assertEqual(self.emitted(short, "short"), self.emitted(long, "long"))

    def assert_formatted(self, source):
        self.assertEqual(format_source(source), source)

    UNIT = """import core.option.{Option}
enum Level { Debug, Text(i32) }
error Broken { Empty }
fn pick(code: i32) -> Broken!Level {
    if code == 0 { return Level.DebugCALL }
    if code == 1 { return fail(Broken.EmptyCALL) }
    return Level.Text(code)
}
fn rank(level: Level, extra: Option(i32)) -> i32 {
    match level {
        Level.Debug { return 0 }
        Level.Text(code) { return code }
    }
}
export fn total(code: i32) -> i32 {
    let found = pick(code) catch Level.DebugCALL
    return rank(found, Option(i32).NoneCALL)
}
"""

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_unit_constructor_emits_the_call_form(self):
        self.assert_same_code(self.UNIT.replace("CALL", ""), self.UNIT.replace("CALL", "()"))
        self.assert_formatted(self.UNIT.replace("CALL", ""))

    def test_unit_constructor_diagnostics_name_what_is_missing(self):
        enums = "import core.option.{Option}\nenum Shape { Dot, Size(i32), Rect { w: i32, h: i32 } }\n"
        for use, message, hint in (
                ("Shape.Size", "Shape.Size needs a payload of type i32", "Write Shape.Size(value)."),
                ("Shape.Rect", "Shape.Rect needs its fields", "Write Shape.Rect { w: i32, h: i32 }."),
                ("Shape.Dot(1)", "Shape.Dot has no payload", "Write Shape.Dot."),
                ("Option(i32).Some", "Option(i32).Some needs a payload of type i32", "Write Option(i32).Some(value)."),
                ("Shape.Round", "Unknown variant Shape.Round", "")):
            with self.subTest(use):
                self.assertEqual(self.diagnostics(f"{enums}fn main() {{ let x = {use} }}\n"), [("E190", message, hint)])

    def test_unit_constructor_of_an_imported_enum(self):
        extra = {"paint.crk": "export enum Color { Red, Blue }\nexport const Limit: i32 = 3\n"
                              "export fn code(c: Color) -> i32 { match c { Color.Red { return 1 } Color.Blue { return 2 } } }\n"}
        for header, name in (("import paint.{Color, code}", "Color"),):
            self.assertEqual(self.diagnostics(f"{header}\nfn main() {{ print(code({name}.Red)) }}\n", extra), [])

    FIELDS = """type Point { x: i32, y: i32 }
type Pair(comptime T: Type) { first: T, second: T }
enum Shape { Dot, Rect { w: i32, h: i32 } }
fn area(shape: Shape) -> i32 {
    match shape {
        Shape.Dot { return 0 }
        Shape.Rect { w, h } { return w * h }
    }
}
export fn total(x: i32) -> i32 {
    let y = x + 1
    let first = Point { XFIELD, YFIELD }
    let pair = Pair(Point) { FIRST, second: Point { x: 1, y: 2 } }
    let w = pair.first.y
    return area(Shape.Rect { WFIELD, h: 2 })
}
"""

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_field_shorthand_emits_the_spelled_form(self):
        short = long = self.FIELDS
        for hole, name in (("XFIELD", "x"), ("YFIELD", "y"), ("FIRST", "first"), ("WFIELD", "w")):
            short, long = short.replace(hole, name), long.replace(hole, f"{name}: {name}")
        self.assert_same_code(short, long)
        self.assert_formatted(short)

    def test_field_shorthand_keeps_the_move_visible(self):
        source = ("type Packet { bytes: Buffer(u8) }\nfn pack() -> !Packet {\n    let bytes = try buffer(u8, 3)\n"
                  "    return Packet { FIELD }\n}\nfn main() {}\n")
        self.assertEqual(self.diagnostics(source.replace("FIELD", "move bytes"))[0][:2],
                         ("E002", "Write bytes: move bytes; a moved field names its source"))
        self.assertEqual(self.diagnostics(source.replace("FIELD", "bytes: move bytes")), [])
        self.assertEqual(self.diagnostics("type P { a: i32, b: i32 }\nfn main() {\n    let a = 1\n    let p = P { a b: 2 }\n}\n")[0][:2],
                         ("E002", "Expected ':', found 'b'"))

    ENDS = """error Refused { Negative }
fn nothing() -> !void {
    RETURN
}
fn check(value: i32, seen: mut i32) -> Refused!void {
    if value < 0 { return fail(Refused.Negative) }
    while seen < value { seen += 1 }
    RETURN
}
fn pick(value: i32, seen: mut i32) -> !void {
    let bytes = try buffer(u8, 3)
    match value {
        0 { return }
        _ { seen += bytes.len as i32 }
    }
    RETURN
}
fn keep(comptime T: Type, space: mut Buffer(T), value: T) -> !void {
    try buffer_push(mut space, value)
    RETURN
}
fn all(value: i32, seen: mut i32) -> !void {
    mut items = try buffer_reserve(i32, 1)
    try keep(i32, mut items, value)
    try nothing()
    check(value, mut seen) catch |_| { return fail("negative") }
    try pick(items[0], mut seen)
    RETURN
}
export fn total(value: i32) -> i32 {
    mut seen = 0
    all(value, mut seen) catch |_| { return -1 }
    return seen
}
"""

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_implicit_success_emits_the_written_return(self):
        # Blanks keep every offset: generated C names of a lowered match carry one.
        self.assert_same_code(self.ENDS.replace("RETURN", "      "), self.ENDS.replace("RETURN", "return"))

    def test_only_a_result_without_a_value_is_implicit(self):
        for result, body, found in (
                ("!void", "", []), ("E!void", "", []), ("void", "", []),
                ("!void", "if x > 0 { return fail(\"x\") }", []),
                ("!void", "while x > 0 { }", []),
                ("!i32", "", [("E105", "Function f may finish without returning !i32")]),
                ("!!void", "", [("E105", "Function f may finish without returning !!void")]),
                ("E!bool", "if x > 0 { return true }", [("E105", "Function f may finish without returning E!bool")])):
            with self.subTest(result=result, body=body):
                source = f"error E {{ A }}\nfn f(x: i32) -> {result} {{ {body} }}\nfn main() {{}}\n"
                self.assertEqual([d[:2] for d in self.diagnostics(source)], found)

    def test_an_owner_left_at_the_implicit_end_is_named_there(self):
        source = (ROOT / "tests" / "reject" / "implicit-success-must-consume.crk").read_text()
        path = self.root / "main.crk"
        path.write_text(source)
        with self.assertRaises(Fault) as caught: checked(path)
        self.assertIn("the end of the function", caught.exception.diagnostic.message)


if __name__ == "__main__":
    unittest.main()
