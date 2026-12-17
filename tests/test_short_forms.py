"""Short spellings of existing syntax (docs/design/syntax-ergonomics.md): each emits the code of its long form."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.tooling.source_formatter import format_source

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
            code = (out / artifact).read_bytes()
            # A written return has a line of its own for a debugger.
            files.append(re.sub(rb"(?m)^#line .*\n", b"", code) if artifact == "module.c" else code)
        return files

    def assert_same_code(self, short, long):
        self.assertNotEqual(short, long)
        self.assertEqual(self.emitted(short, "short"), self.emitted(long, "long"))

    def assert_formatted(self, source):
        self.assertEqual(format_source(source), source)

    UNIT = """import "core:option"
enum Level { Debug, Text(i32) }
error Broken { Empty }
fn pick(code: i32) -> Broken!Level {
    if code == 0 { return Level.DebugCALL }
    if code == 1 { fail Broken.EmptyCALL }
    return Level.Text(code)
}
fn rank(level: Level, extra: option.Option(i32)) -> i32 {
    match level {
        Level.Debug { return 0 }
        Level.Text(code) { return code }
    }
}
export fn total(code: i32) -> i32 {
    let found = pick(code) catch Level.DebugCALL
    return rank(found, option.Option(i32).NoneCALL)
}
"""

    def test_unit_constructor_has_no_call_form(self):
        self.assertEqual(self.diagnostics(self.UNIT.replace("CALL", "")), [])
        self.assertEqual([code for code, _, _ in self.diagnostics(self.UNIT.replace("CALL", "()"))], ["E190"])
        self.assert_formatted(self.UNIT.replace("CALL", ""))

    def test_unit_constructor_diagnostics_name_what_is_missing(self):
        enums = "import \"core:option\"\nenum Shape { Dot, Size(i32), Rect { w: i32, h: i32 } }\n"
        for use, message, hint in (
                ("Shape.Size", "Shape.Size needs a payload of type i32", "Write Shape.Size(value)."),
                ("Shape.Rect", "Shape.Rect needs its fields", "Write Shape.Rect { w: i32, h: i32 }."),
                ("Shape.Dot(1)", "Shape.Dot has no payload", "Write Shape.Dot."),
                ("option.Option(i32).Some", "Option(i32).Some needs a payload of type i32", "Write Option(i32).Some(value)."),
                ("Shape.Round", "Unknown variant Shape.Round", "")):
            with self.subTest(use):
                self.assertEqual(self.diagnostics(f"{enums}fn main() {{ let x = {use} }}\n"), [("E190", message, hint)])

    def test_unit_constructor_of_an_imported_enum(self):
        extra = {"paint.crk": "pub enum Color { Red, Blue }\npub const Limit: i32 = 3\n"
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
        source = ("import \"base:mem\"\ntype Packet { bytes: Buffer(u8) }\nfn pack() -> mem.Error!Packet {\n    mut heap = system_allocator()\n    let bytes = try buffer(u8, mut heap, 3)\n"
                  "    return Packet { FIELD }\n}\nfn main() {}\n")
        self.assertEqual(self.diagnostics(source.replace("FIELD", "move bytes"))[0][:2],
                         ("E002", "Write bytes: move bytes; a moved field names its source"))
        self.assertEqual(self.diagnostics(source.replace("FIELD", "bytes: move bytes")), [])
        self.assertEqual(self.diagnostics("type P { a: i32, b: i32 }\nfn main() {\n    let a = 1\n    let p = P { a b: 2 }\n}\n")[0][:2],
                         ("E002", "Expected ':', found 'b'"))

    ENDS = """import "base:mem"
error Error { include mem.Error, Negative = "negative" }
error Refused { Negative }
fn nothing() -> Error!void {
    RETURN
}
fn check(value: i32, seen: mut i32) -> Refused!void {
    if value < 0 { fail Refused.Negative }
    while seen < value { seen += 1 }
    RETURN
}
fn pick(value: i32, seen: mut i32) -> Error!void {
    mut heap = system_allocator()
    let bytes = try buffer(u8, mut heap, 3)
    match value {
        0 { return }
        _ { seen += bytes.len as i32 }
    }
    RETURN
}
fn keep(comptime T: Type, space: mut Buffer(T), value: T) -> Error!void {
    try buffer.push(mut space, value)
    RETURN
}
fn all(value: i32, seen: mut i32) -> Error!void {
    mut heap = system_allocator()
    mut items = try buffer.reserve(i32, mut heap, 1)
    try keep(i32, mut items, value)
    try nothing()
    check(value, mut seen) catch |_| { fail Error.Negative }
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
                ("Error!void", "", []), ("E!void", "", []), ("void", "", []),
                ("Error!void", "if x > 0 { fail Error.X }", []),
                ("Error!void", "while x > 0 { }", []),
                ("Error!i32", "", [("E105", "Function f may finish without returning Error!i32")]),
                ("Error!Error!void", "", [("E105", "Function f may finish without returning Error!Error!void")]),
                ("E!bool", "if x > 0 { return true }", [("E105", "Function f may finish without returning E!bool")])):
            with self.subTest(result=result, body=body):
                source = f"error Error {{ X = \"x\" }}\nerror E {{ A }}\nfn f(x: i32) -> {result} {{ {body} }}\nfn main() {{}}\n"
                self.assertEqual([d[:2] for d in self.diagnostics(source)], found)

    def test_an_owner_left_at_the_implicit_end_is_named_there(self):
        source = (ROOT / "tests" / "reject" / "implicit-success-must-consume.crk").read_text()
        path = self.root / "main.crk"
        path.write_text(source)
        with self.assertRaises(Fault) as caught: checked(path)
        self.assertIn("the end of the function", caught.exception.diagnostic.message)

    ARRAYS = """const SIZE: usize = 5
const TABLE: [SIZE]u8 = [SIZE]u8 { FIVE(7) }
type Point { x: i32, y: i32 }
export fn total(seed: i32, at: usize) -> i32 {
    mut counts = [8]i32 { EIGHT(0) }
    counts[at] += seed
    let points = [2]Point { TWO(Point { x: seed, y: -2 }) }
    let sizes = [SIZE]usize { FIVE(at) }
    return counts[0] + points[1].x + sizes[3] as i32 + TABLE[2] as i32
}
"""

    def test_a_test_with_try_ends_in_success_at_its_brace(self):
        owner = ('import "base:cleanup"\nimport "base:mem"\n' "type File { data: ByteBuilder }\nimpl cleanup.MustConsume for File {}\n"
                 "fn open(size: usize) -> mem.Error!File { mut heap = system_allocator() return File { data: try byte_builder_with_capacity(mut heap, size) } }\nfn main() {}\n")
        path = self.root / "main.crk"
        path.write_text(owner + 'test "leaks" {\n    let f = try open(3)\n    print(1)\n}\n')
        with self.assertRaises(Fault) as raised: checked(path)
        fault = raised.exception.diagnostic
        self.assertEqual(fault.code, "E331")
        self.assertIn("the end of the function", fault.message)

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_repeat_emits_the_written_elements(self):
        short = long = self.ARRAYS
        for word, count in (("FIVE", 5), ("EIGHT", 8), ("TWO", 2)):
            hole = re.compile(word + r"\((.*)\) }")
            short = hole.sub(lambda m: f"repeat {m[1]} }}", short)
            long = hole.sub(lambda m: ", ".join([m[1]] * count) + " }", long)
        self.assert_same_code(short, long)
        self.assert_formatted(short)

    def test_repeat_diagnostics(self):
        for body, code, message in (
                ("[2]i32 { repeat next() }", "E103", "repeat takes a value that can be copied without running code again"),
                ("[2]P { repeat P { x: next() } }", "E103", "repeat takes a value that can be copied without running code again"),
                ("[2]i32 { repeat may() catch 0 }", "E002", "repeat takes a value that can be copied without running code again"),
                ("[2]i32 { repeat may() catch |_| 0 }", "E002", "repeat takes a value that can be copied without running code again"),
                ("[2]i32 { repeat 1, 2 }", "E002", "repeat takes one value and fills the whole array"),
                ("[2]i32 { repeat 1 2 }", "E002", "repeat takes one value and fills the whole array"),
                ("[2]i32 { repeat }", "E002", "repeat needs a value"),
                ("[2]i32 { repeat true }", "E103", "Expected i32, found bool"),
                ("[100][100]i32 { repeat [100]i32 { repeat 0 } }", "E181", "repeat writes out at most 8192 values, found 10000"),
                ("[90][90]i32 { repeat [90]i32 { repeat 0 } }", None, None),
                ("[2][TWO]i32 { repeat [TWO]i32 { repeat 0 } }", None, None),
                ("[TWO][200][90]i32 { repeat [200][90]i32 { repeat [90]i32 { repeat 0 } } }", "E181",
                 "repeat writes out at most 8192 values, found 18000"),
                ("[2]P { repeat P { x: 1 } }", None, None), ("[1]i32 { (repeat) }", None, None),
                ("[2]i32 { repeat(1), repeat(2) }", None, None), ("[2]i32 { repeat -repeat }", None, None)):
            with self.subTest(body):
                # "repeat" names a parameter in value() and a function in main().
                function = "fn repeat(v: i32) -> i32 { return v }\n" if "repeat(" in body else ""
                source = (f"const TWO: usize = 2\ntype P {{ x: i32 }}\nerror Error {{ Failed }}\n{function}fn next() -> i32 {{ return 1 }}\nfn may() -> Error!i32 {{ return 1 }}\n"
                          f"fn value({'x' if function else 'repeat'}: i32) {{ let items = {body} print(items.len) }}\nfn main() {{ value(1) }}\n")
                found = self.diagnostics(source)
                self.assertEqual(found[0][:2] if found else (None, None), (code, message))

    def test_a_wrong_element_count_suggests_repeat(self):
        self.assertEqual(self.diagnostics("fn main() { print([3]i32 { 0 }) }\n"),
                         [("E103", "Array initializer length does not match its type",
                           "Found 1 values for [3]i32; { repeat value } fills the whole array with one value.")])

    def test_repeat_takes_an_imported_constant_length(self):
        extra = {"limits.crk": "pub const MAX: usize = 4\n"}
        for header, size in (("import limits.{MAX}", "MAX"),):
            source = f"{header}\nfn main() {{ print([{size}]i32 {{ repeat 3 }}) }}\n"
            self.assertEqual(self.diagnostics(source, extra), [])


if __name__ == "__main__":
    unittest.main()
