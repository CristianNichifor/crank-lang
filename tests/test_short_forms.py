"""Short spellings of existing syntax (docs/SYNTAX-ERGONOMICS.md): each emits the code of its long form."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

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
        return [(d.code, d.message, d.hint) for d in compile_path(path)[2]]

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


if __name__ == "__main__":
    unittest.main()
