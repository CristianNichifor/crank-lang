"""Errors that carry data (SPEC "Errors that carry data"): declarations, the stores of the check and editor support."""
from pathlib import Path
import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.backends.c import wasm_tasks  # noqa: E402
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.backends.direct_wasm import wasm_worker_pool  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.incremental import module_c, program_join  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore  # noqa: E402
from crank_lang.ir.pass_verify import verification  # noqa: E402
from crank_lang.interpreter.runtime import Interpreter  # noqa: E402
from crank_lang.tooling.lsp_server import Server  # noqa: E402
from crank_lang.tooling.module_api import api  # noqa: E402
from crank_lang.tooling.source_formatter import format_source, significant  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from native_fixture import temporary_library  # noqa: E402
from test_check_watch import Script  # noqa: E402
from test_module_cache import NewProcess  # noqa: E402
from test_module_store import shown, whole  # noqa: E402
from test_typed_errors import crank, outputs  # noqa: E402

# A parser as the formatter of Crank would write it: the place and what was expected leave with the error.
LEXER = """import "base:mem"
pub enum Word { Colon, Comma }
pub error LexError { include mem.Error, Expected { token: u32, wanted: Word } = "unexpected text", Deep }
export fn expect(n: u32) -> LexError!u32 {
    if n == 1 { fail LexError.Expected { token: 41, wanted: Word.Comma } }
    if n == 2 { fail LexError.Deep }
    return n
}
export fn twice(n: u32) -> LexError!u32 { return try expect(n) * 2 }
export fn plain(n: u32) -> u32 { return n + 1 }
"""
MAIN = """import lexer.{LexError, Word, expect, twice, plain}
error Failure { Own { at: u8 }, include LexError }
fn go(n: u32) -> Failure!u32 {
    if n == 3 { fail Failure.Own { at: 9 } }
    return try twice(n) + plain(0)
}
fn show(e: Failure) {
    match e {
        Failure.Own { at } { print(at) }
        Failure.Expected { token, wanted } { print(token, wanted) }
        Failure.Deep, Failure.OutOfMemory { print(error_message(e)) }
    }
}
fn main() { for n in 0 as u32..4 { print(go(n) catch |e| { show(e) continue }) } }
"""
# Tasks of a worker pool, whose results pass through shared memory.
POOL = """error Low { include task.Error, First { at: u32, on: bool } = "first", Third { at: i64 } }
fn work(n: i64) -> Low!i64 {
    if n == 3 { fail Low.First { at: 11, on: true } }
    if n == 5 { fail Low.Third { at: -33 } }
    mut sum = n
    for _ in 0..1000 { sum = (sum ^ 5) + 3 - 3 }
    if sum == 1 { return 1 }
    return n
}
fn update(ex: task.Executor, n: i64) -> Low!i32 {
    mut total: i64 = 0
    try task_scope group = task.scope(ex, task.Policy.join_all) {
        let a = try spawn group, work(n)
        let b = try spawn group, work(1)
        total = try task.join(move a) + try task.join(move b)
    }
    return total as i32
}
fn code(ex: task.Executor, n: i64) -> i32 {
    return update(ex, n) catch |e| {
        match e {
            Low.First { at, on } { if on { return at as i32 } return 1 }
            Low.Third { at } { return at as i32 }
            Low.Cancelled, Low.DeadlineExceeded { return 2 }
        }
    }
}
fn main(host: Host) -> i32 {
    if code(task.parallel(host), 3) != 11 { return 1 }
    if code(task.parallel(host), 5) != -33 { return 2 }
    if code(task.parallel(host), 7) != 8 { return 3 }
    return 0
}
"""
OUTPUT = ["1", "41 Word.Comma", "LexError.Deep", "9"]
# States of lexer.crk: what a reader of the enum sees changes in all but the first two, and the last three do not fit main.crk.
STATES = [LEXER, LEXER.replace("return n + 1", "return n + 2"),
          LEXER.replace("token: u32", "token: i32"),
          LEXER.replace("token: u32", "token: u16"),
          LEXER.replace("{ token: u32, wanted: Word } =", "{ wanted: Word, token: u32 } ="),
          LEXER.replace("token: u32, wanted: Word }", "token: u32, wanted: u32 }").replace("wanted: Word.Comma", "wanted: 7"),
          LEXER.replace("token: u32, wanted: Word }", "token: u32, wanted: Word, more: u8 }").replace("token: 41,", "more: 1, token: 41,"),
          LEXER.replace("{ token: u32, wanted: Word } =", "=").replace("Expected { token: 41, wanted: Word.Comma }", "Expected"),
          LEXER.replace("token: u32, wanted: Word }", "token: str, wanted: Word }").replace("token: 41", 'token: "x"')]


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.entry = self.folder / "main.crk"
        self.write("lexer.crk", LEXER); self.write("main.crk", MAIN)

    def write(self, name, text): (self.folder / name).write_text(text)

    def output(self):
        lines = []
        Interpreter(checked(self.entry), lines.append).run("main")
        return lines


class DeclarationTests(Folder):
    def faults(self, text):
        self.write("main.crk", text + "\nfn main() {}\n")
        return [(d.code, d.message) for d in compile_path(self.entry)[2]]

    def test_the_program_runs(self): self.assertEqual(self.output(), OUTPUT)

    def test_size_counts_usize_as_8_and_an_enum_as_4(self):
        word = "enum Word { A, B }\nerror Reason { C, D }\n"
        for fields, size in (("a: usize", 8), ("a: u32, b: Word", 8), ("a: Reason, b: Word", 8), ("a: f64", 8),
                             ("a: u8, b: u32, c: u16, d: bool", 8), ("a: usize, b: bool", 9), ("a: u32, b: Word, c: u8", 9),
                             ("a: f64, b: f64", 16)):
            with self.subTest(fields):
                found = self.faults(f"{word}error E {{ Bad {{ {fields} }} }}")
                expected = [] if size <= 8 else [("E310", f"The fields of Bad take {size} bytes; an error carries at most 8 for now")]
                self.assertEqual(found, expected)

    def test_an_unfit_field_is_reported_once_where_it_is_declared(self):
        bad = LEXER.replace("token: u32", "token: str").replace("token: 41", 'token: "x"')
        self.write("lexer.crk", bad)
        found = [d for d in compile_path(self.entry)[2] if d.code == "E310"]
        self.assertEqual([(Path(d.token.file).name, d.message) for d in found], [("lexer.crk", "An error cannot carry token of type str")])

    def test_the_formatter_keeps_fields_and_message(self):
        source = 'error E{Bad{at:u32,wanted:u8}="bad",include{a:u8},Plain}\nfn main(){}\n'
        formatted = format_source(source)
        self.assertEqual(significant(formatted), significant(source))
        self.assertEqual(format_source(formatted), formatted)
        self.write("main.crk", formatted)
        self.assertEqual(compile_path(self.entry)[2], [])

    def test_the_api_names_the_data_that_an_include_brings(self):
        self.write("api.crk", LEXER + "pub error Outer { include LexError, Own }\npub error Plain { include mem.Error }\n")
        with patch("sys.stdout", io.StringIO()) as out: api(self.folder / "api.crk")
        text = out.getvalue()
        self.assertIn("pub error Outer { include LexError, Own }\n    // data through include: Expected { token: u32, wanted: Word }\n", text)
        self.assertEqual(text.count("data through include"), 1)


class StoreTests(Folder):
    """An edit of the fields reaches every module that reads the enum, also through an include."""

    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patched = patch.dict(os.environ, {"XDG_CACHE_HOME": home.name})
        patched.start()
        self.addCleanup(patched.stop)

    def test_kept_modules_and_the_cache_answer_as_a_whole_check(self):
        kept, cached = ModuleStore(self.entry), NewProcess(self.entry)
        faulty = 0
        for state in [*STATES, *reversed(STATES), STATES[4], STATES[0], STATES[3]]:
            self.write("lexer.crk", state)
            expected = whole(self.entry)
            faulty += bool(expected)
            self.assertEqual(shown(kept.check().diagnostics), expected)
            self.assertEqual(shown(cached.check().diagnostics), expected)
        self.assertEqual(faulty, 6)

    def test_watch_answers_as_a_new_check(self):
        write = lambda text: lambda: self.write("lexer.crk", text)
        steps = [step for state in (STATES[2], STATES[6], STATES[4], STATES[8], STATES[0]) for step in (write(state), *[None] * 8)]
        statuses = [status for status, _ in Script(self, [self.entry], steps).play()]
        self.assertEqual(statuses, [0, 0, 1, 0, 1, 0])


    def test_kept_c_text_follows_the_data(self):
        # middle.crk names no field, so only the convention of its results follows the enum of lexer.crk.
        self.write("middle.crk", "import lexer.{LexError, expect}\n"
                   "export fn thrice(n: u32) -> LexError!u32 { let held = expect(n) return try held * 3 }\n"
                   "export fn passed(n: u32) -> LexError!void { let _n = try expect(n) }\n")
        self.write("main.crk", "import middle.{thrice, passed}\nfn main() {\n"
                   "    for n in 0 as u32..3 { passed(n) catch |e| { print(e) } print(thrice(n) catch |e| { print(error_message(e)) continue }) }\n}\n")
        self.addCleanup(module_c.FORGET.clear)
        store = module_c.keep(program_join.keep(ModuleStore(self.entry)))
        texts = set()
        fitting = [state for state in STATES if "more: u8" not in state and "token: str" not in state]
        for state in [*fitting, *reversed(fitting)]:
            self.write("lexer.crk", state)
            program_join.check_program(store)
            result = module_c.emit(store, verified=True)
            self.assertIsNone(module_c.difference(result, module_c.clean(store)))
            texts.add(result.source)
        self.assertEqual(len(texts), len(fitting))


class BackendTests(Folder):
    FIXTURES = [ROOT / "tests" / name for name in ("pass/error-data.crk", "pass/error-data-ranges.crk", "pass/error-data-joined.crk",
                                                   "pass/error-data-modules.crk", "pass/error-data-shared.crk",
                                                   "pass/error-data-tasks.crk", "exit/error-data-main.crk")]

    def test_fixtures_agree_on_four_backends(self):
        for source in self.FIXTURES:
            found = outputs(source, self.folder, status=int("exit" in source.parts))
            self.assertEqual(set(found.values()), {found["interpreter"]}, (source.name, found))
        crank("test", self.FIXTURES[0], "--backend", "all")

    def test_a_fail_of_a_wide_enum_costs_direct_wasm_what_one_of_a_narrow_enum_costs(self):
        def cost(variants):
            sizes = []
            for fails in (10, 30):
                kinds = ("{ a: u32, b: u32 }", "{ a: u8, b: u32 }", "")
                self.write("main.crk", f"""error E {{ {", ".join(f"V{i} {kinds[i % 3]}" for i in range(variants))} }}
fn at(n: u32) -> E {{
    if n % 2 == 0 {{ return E.V1 {{ a: 1, b: n }} }}
    return E.V0 {{ a: n, b: 1 }}
}}
fn f(n: u32) -> E!u32 {{
    {" ".join(f"if n == {i} {{ fail at(n) }}" for i in range(fails))}
    return n
}}
fn main() {{ for n in 0 as u32..99 {{ print(f(n) catch 0) }} }}
""")
                sizes.append(len(DirectWasmBackend(checked(self.entry)).generate()[0]))
            return sizes[1] - sizes[0]
        self.assertEqual(cost(40), cost(4))

    @unittest.skipUnless(shutil.which("clang") and host_target().program_name == "program", "needs ELF or Mach-O Clang")
    def test_native_c_is_sound_in_registers_and_through_memory(self):
        for fixture in self.FIXTURES[:3]:
            with verification("native"): text = CBackend(checked(fixture)).generate()[0]
            # The other branch of the macros is that of Wasm and of clang-cl.
            memory = text.replace("#if !defined(__wasm__) && !defined(UNI_MSVC)\n#define UNI_DRES", "#if 0\n#define UNI_DRES")
            self.assertNotEqual(memory, text)
            expected = crank("run", fixture).stdout
            for source in (text, memory):
                (self.folder / "data.c").write_text(source)
                subprocess.run(["clang", "-std=c11", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                                self.folder / "data.c", "-lm", "-o", self.folder / "data"], check=True, capture_output=True, timeout=300)
                ran = subprocess.run([self.folder / "data"], capture_output=True, timeout=60)
                self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, expected, b""))

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_data_crosses_a_worker_pool(self):
        self.write("main.crk", POOL)
        for pool in (wasm_worker_pool, wasm_tasks) if shutil.which("clang") else (wasm_worker_pool,):
            report = json.loads(pool.run(checked(self.entry), workers=2))
            self.assertEqual((report["result"], report["submissions"]), (0, 3))

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_c_gets_the_code_and_the_header_says_so(self):
        self.write("lib.crk", LEXER.replace("export fn plain", """export extern "C" fn parse_one(n: u32) -> LexError!u32 { return try twice(n) }
export fn plain"""))
        crank("build", self.folder / "lib.crk", "--target", "native", "-o", self.folder)
        self.assertIn("the data of Expected does not leave the library", (self.folder / "module.h").read_text())
        built = next(self.folder / name for name in ("module.so", "module.dylib", "module.dll") if (self.folder / name).exists())
        with temporary_library(built) as library:
            out = ctypes.c_uint32(5)
            self.assertEqual([(library.parse_one(n, ctypes.byref(out)), out.value) for n in (3, 1, 2)], [(0, 6), (2, 6), (3, 6)])


class EditorTests(Folder):
    def setUp(self):
        super().setUp()
        self.server = Server(io.BytesIO())

    def open(self, text):
        self.write("main.crk", text)
        self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": self.entry.as_uri(), "text": text}}})

    def at(self, text, spelling, skip=0):
        start = -1
        for _ in range(skip + 1): start = text.index(spelling, start + 1)
        line = text.count("\n", 0, start)
        return {"textDocument": {"uri": self.entry.as_uri()}, "position": {"line": line, "character": start - text.rfind("\n", 0, start) - 1}}

    def test_hover_definition_and_rename_know_the_fields(self):
        self.open(MAIN)
        self.assertIn("Own { at: u8 }", self.server.hover(self.at(MAIN, "Own {"))["contents"]["value"])
        self.assertIn("at: u8", self.server.hover(self.at(MAIN, "at: 9"))["contents"]["value"])
        for place in ("at: 9", "at } {"):
            found, = self.server.definition(self.at(MAIN, place))
            self.assertEqual(found["range"]["start"], self.at(MAIN, "at: u8")["position"])
        found, = self.server.definition(self.at(MAIN, "token, wanted"))
        self.assertEqual(Path(found["uri"]).name, "lexer.crk")

    def test_an_arm_for_several_variants_with_other_fields_says_what_is_wrong(self):
        """The braces of the first variant are its pattern there, so "a binding is required" would not help."""
        for head in ("Bad.At { line, column: _ }, Bad.After { line, column: _ }", "Bad.At { line, column }, Bad.After { line, column }"):
            with self.subTest(head):
                found = compile_source("error Bad { At { line: u16, column: u16 }, After { line: u32, column: u16 }, Other }\n"
                                        f"fn f(e: Bad) {{ match e {{ {head} {{ print(line) }} Bad.Other {{}} }} }}\nfn main() {{}}\n")[3][0]
                self.assertEqual(found.code, "E190")
                self.assertNotIn("require a binding", found.message)
                self.assertEqual(found.message, "line has type u32 in After, but u16 in At")
                self.assertIn("Write a separate arm for After", found.hint)

    def test_missing_arms_are_added_for_variants_with_data(self):
        text = MAIN.replace("        Failure.Own { at } { print(at) }\n", "")
        self.open(text)
        analysis = self.server.analysis(str(self.entry))
        found = [self.server._diagnostic(analysis.line_index(str(self.entry)), d) for d in analysis.grouped[str(self.entry)]]
        self.assertEqual([d["code"] for d in found], ["E192"])
        action, = self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.entry.as_uri()}, "context": {"diagnostics": found}}})
        self.assertIn("Failure.Own(payload) { assert(false) }", action["edit"]["changes"][self.entry.as_uri()][0]["newText"])


if __name__ == "__main__":
    unittest.main()
