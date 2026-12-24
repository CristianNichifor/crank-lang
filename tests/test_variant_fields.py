"""Enum variants with named fields (docs/status/language-gaps.md 4.3): lowering, modules and editor support."""
from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.tooling.source_formatter import format_source, significant

ROOT = Path(__file__).resolve().parent.parent
FAILS = 'import "base:mem"\nerror Error { include mem.Error }\n'
BODY = """fn area(s: ref Shape) -> i32 {
    match borrow s {
        Shape.Dot { return 0 }
        Shape.Rect(r) { return r.w * r.h }
        Shape.Text(t) { return t.id + (t.bytes.len as i32) }
    }
}
fn take(s: Shape) -> i32 {
    match move s {
        Shape.Dot { return 0 }
        Shape.Rect(r) { return r.w + r.h }
        Shape.Text(t) { return t.id }
    }
}
fn build(n: i32) -> Error!i32 {
    mut heap = system_allocator()
    let s = Shape.Rect RECT
    let t = Shape.Text TEXT
    let seen = area(s) + area(t)
    let first = take(move s)
    return seen + first + take(move t)
}
export extern "C" fn compute(n: i32) -> i32 { return build(n) catch -1 }
fn main() { print(compute(5)) print(Shape.Rect PRINTED) }
"""
RECORDS = """type Rect { w: i32, h: i32 }
type Text { bytes: Buffer(u8), id: i32 }
enum Shape { Dot, Rect(Rect), Text(Text) }
"""
NAMED = "enum Shape { Dot, Rect { w: i32, h: i32 }, Text { bytes: Buffer(u8), id: i32 } }\n"


def program(named):
    """One program in the named-field form or in the single-record form, with equal line numbers."""
    body = FAILS + (NAMED + "\n\n" if named else RECORDS) + BODY
    for hole, variant, fields in (("RECT", "Rect", "{ w: n, h: 4 }"), ("TEXT", "Text", "{ bytes: try buffer(u8, mut heap, 3), id: n }"),
                                  ("PRINTED", "Rect", "{ w: 1, h: 2 }")):
        body = body.replace(hole, fields if named else f"({variant} {fields})")
    return body.replace("Rect (", "Rect(").replace("Text (", "Text(")


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


class VariantFieldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def output(self, main, extra=None):
        for name, source in (extra or {}).items():
            (self.root / name).write_text(source)
        path = self.root / "main.crk"
        path.write_text(main)
        lines = []
        vm = Interpreter(checked(path), lines.append)
        vm.run("main")
        self.assertEqual(vm.live, 0)
        return lines

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_emitted_code_and_layouts_equal_the_single_record_form(self):
        path = self.root / "main.crk"
        built = {}
        for named in (True, False):
            path.write_text(program(named))
            files = {}
            for engine, name in (("clang", "module.c"), ("clang", "module.layouts.json"), ("direct", "module.wasm")):
                out = self.root / f"{engine}-{named}"
                if not out.exists():
                    done = run(sys.executable, "crank", "build", "--target", "wasm", "--wasm-backend", engine, "-o", out, path)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                files[name] = (out / name).read_bytes()
            files["module.c"] = self.types_by_content(files["module.c"].decode())
            files["module.layouts.json"] = json.loads(files["module.layouts.json"].replace(b"Shape@", b""))
            built[named] = files
        self.assertEqual(built[True], built[False])

    def types_by_content(self, text):
        """(definitions and layout checks of the types, every other line in order), with each
        type named by its fields: its C name, which also orders those lines, comes from its
        declaration, and the two programs declare it differently."""
        names = {}

        def renamed(line):
            return re.sub(r"\buni_type_\w+", lambda match: names[match[0]], line)
        types, rest = [], []
        for line in text.splitlines():
            defined = re.fullmatch(r"(typedef .*\W)(uni_type_\w+);", line)
            if defined:
                names[defined[2]] = "<" + renamed(defined[1]) + ">"
            (types if defined or line.startswith("_Static_assert(") else rest).append(renamed(line))
        self.assertEqual(len(set(names.values())), len(names), "two types with the same fields")
        self.assertGreater(len(names), 2)
        return sorted(types), rest

    def messages(self, main, extra=None):
        for name, source in {"main.crk": main, **(extra or {})}.items(): (self.root / name).write_text(source)
        return [d.message for d in compile_path(self.root / "main.crk")[2]]

    def test_diagnostics_name_the_variant_as_the_source_does(self):
        enums = """pub enum Shape { Dot, Rect { w: i32, h: i32 } }
pub enum Slot(comptime T: Type) { Empty, Full { item: T, n: i32 } }
"""
        body = """fn want(x: i32) {}
fn plain(s: Shape) { match s { Shape.Rect(r) { want(r) let q = r.q } Shape.Dot {} } }
fn nested(s: Slot(Slot(i32))) { match s { Slot.Full(r) { want(r) } Slot.Empty {} } }
fn generic(comptime T: Type, s: Slot(T)) { match s { Slot.Full(r) { want(r) } Slot.Empty {} } }
fn whole(s: Slot(u8)) { want(s) }
fn main() {}
"""
        expected = ["Expected i32, found Shape.Rect", "Type Shape.Rect has no field q",
                    "Expected i32, found Slot(Slot(i32)).Full", "Expected i32, found Slot(T).Full",
                    "Expected i32, found Slot(u8)"]
        self.assertEqual(self.messages(enums + body), expected)
        self.assertEqual(self.messages("import shapes.{Shape, Slot}\n" + body, {"shapes.crk": enums}), expected)

    def test_enums_cross_module_boundaries(self):
        shapes = """module shapes
pub enum Shape { Dot, Rect { w: i32, h: i32 } }
pub enum Slot(comptime T: Type) { Empty, Full { item: T, n: i32 } }
export fn square(n: i32) -> Shape { return Shape.Rect { w: n, h: n } }
"""
        lines = self.output("""import shapes.{Shape,Slot,square}
type Rect { other: i32 }
fn area(s: Shape) -> i32 { match s { Shape.Rect { w, h } { return w * h } Shape.Dot { return 0 } } }
fn main() {
    print(area(square(3)) + area(Shape.Rect { w: 2, h: 5 }))
    match (Slot(i32).Full { item: 4, n: 1 }) { Slot.Full { item, n } { print(item + n) } Slot.Empty {} }
    print(Rect { other: 1 })
}
""", {"shapes.crk": shapes})
        self.assertEqual(lines, ["19", "5", "Rect {other: 1}"])

    def test_qualified_enums(self):
        (self.root / "crank.toml").write_text('[collections]\nlib = "lib"\n')
        (self.root / "lib").mkdir()
        (self.root / "lib" / "shapes.crk").write_text(
            "module shapes\npub enum Shape { Dot, Rect { w: i32, h: i32 } }\n"
            "pub enum Slot(comptime T: Type) { Empty, Full { item: T } }\npub type Size { n: i32 }\n")
        from crank_lang.frontend.lockfile import lock_command
        self.assertEqual(lock_command(self.root, out=lambda line: None), 0)
        lines = self.output("""import "lib:shapes"
import "lib:shapes" as Other
fn area(s: shapes.Shape) -> i32 { match s { shapes.Shape.Rect { w, h } { return w * h } shapes.Shape.Dot { return 0 } } }
fn main() {
    print(area(shapes.Shape.Rect { w: 2, h: 5 }))
    match (shapes.Slot(i32).Full { item: 4 }) { shapes.Slot.Full { item } { print(item) } shapes.Slot.Empty {} }
    let size = Other.Size { n: 6 }
    print(size.n)
}
""")
        self.assertEqual(lines, ["10", "4", "6"])

    def test_a_field_binding_hides_a_constant_and_a_label_is_not_a_pattern(self):
        self.assertEqual(self.output("""enum Shape { Dot, Rect { w: i32, h: i32 } }
const w: i32 = 9
fn f(s: Shape) -> i32 { match s { Shape.Rect { w, h } { return w + h } Shape.Dot { return w } } }
fn main() {
    print(f(Shape.Rect { w: 1, h: 2 }))
    print(f(Shape.Dot))
    match Shape.Dot { Shape.Dot { outer: while true { break outer } } _ {} }
}
"""), ["3", "9"])

    def test_drop_fields_are_destroyed_once(self):
        self.assertEqual(self.output("""import "base:cleanup"
type File { fd: i32 }
impl cleanup.Cleanup for File { fn cleanup(self: mut File) { print(self.fd) } }
enum Link { None, Both { a: File, n: i32, b: File } }
fn make() -> Link { return Link.Both { a: File { fd: 3 }, n: 1, b: File { fd: 4 } } }
fn main() {
    match make() { Link.Both { a, n, b: _ } { print(100 + n) print(a.fd) } Link.None {} }
    let kept = make()
    match borrow kept { Link.Both { a, n: _, b } { print(a.fd + b.fd) } Link.None {} }
}
"""), ["4", "101", "3", "3", "7", "4", "3"])

    def test_an_ignored_field_that_must_be_consumed_is_named(self):
        with self.assertRaises(Fault) as caught:
            self.output("""import "base:cleanup"
type File { data: Buffer(u8) }
impl cleanup.MustConsume for File {}
enum Link { None, Open { file: File, n: i32 } }
fn f(l: Link) { match move l { Link.Open { file: _, n } { print(n) } Link.None {} } }
fn main() {}
""")
        self.assertEqual(caught.exception.diagnostic.code, "E331")
        self.assertIn("ignored field file", caught.exception.diagnostic.message)

    def test_formatter_spaces_fields_and_patterns(self):
        source = ("enum S{Dot,Rect{w:i32,h:i32}}\nfn f(s:S)->i32{match s{\nS.Rect{w,h:_}{return w}\nS.Dot{return 0}\n}}\n"
                  "fn main(){print(f(S.Rect{w:1,h:2}))}\n")
        formatted = format_source(source)
        self.assertIn("S.Rect {w, h: _} {return w}", formatted)
        self.assertEqual(significant(formatted), significant(source))
        self.assertEqual(format_source(formatted), formatted)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixture_agrees_on_four_backends(self):
        path = ROOT / "tests/pass/variant-fields.crk"
        expected = "Op.Shift(Shift {by: 3, wide: true})"
        done = run(sys.executable, "crank", "run", path)
        self.assertEqual(done.stdout.splitlines()[:1], [expected], done.stderr)
        for label, flags in (("native", ["--target", "native"]),
                             ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                             ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
            out = self.root / label
            built = run(sys.executable, "crank", "build", *flags, "-o", out, path)
            self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
            ran = run(out / host_target().program_name) if label == "native" else run("node", "runtime/js/wasm-call.mjs", out, "__run")
            self.assertEqual((ran.returncode, ran.stdout.strip()), (0, expected), label + ran.stderr)


if __name__ == "__main__":
    unittest.main()
