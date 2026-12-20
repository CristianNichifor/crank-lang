"""Exclusive dispatch loans retain their caller's place only during the call."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.checks.fuzz_differential import execute_checked
from tools.profiling.wasm_instruction_profile import run_main


SOURCE = Path(__file__).parent / "pass" / "dyn-mutable.crk"
SETTER = """trait Set { fn write(self: mut Self, n: i32) }
type Cell { x: i32 }
impl Set for Cell { fn write(self: mut Self, n: i32) { self = Cell { x: n } } }
fn set(s: mut dyn Set, n: i32) { Set.write(mut s, n) }
"""


class MutableDynTests(unittest.TestCase):
    def reject(self, source, code):
        _, _, checker, diagnostics = compile_source(SETTER + source)
        if diagnostics:
            actual = diagnostics[0]
        else:
            with self.assertRaises(Fault) as failed:
                lower(checker)
            actual = failed.exception.diagnostic
        self.assertEqual(actual.code, code, actual)

    def test_explicit_named_exclusive_place(self):
        for code, body in (
                ("E110", "let x = Cell { x: 0 } set(dyn(Set, mut x), 1)"),
                ("E171", "mut x = Cell { x: 0 } set(dyn(Set, ref x), 1)"),
                ("E171", "mut x = Cell { x: 0 } set(dyn(Set, mut x.x), 1)"),
                ("E171", "mut x = Cell { x: 0 } set(dyn(Set, mut x), x.x)"),
                ("E171", "mut x = Cell { x: 0 } set(dyn(Set, mut x), 1 + x.x * 2)"),
                ("E172", "mut x = Cell { x: 0 } let y = ref x.x set(dyn(Set, mut x), y + 1)"),
                ("E172", "mut x = Cell { x: 0 } let y = mut x.x set(dyn(Set, mut x), 2 * y)"),
                ("E172", "mut x = Cell { x: 0 } let y = ref x set(dyn(Set, mut x), 1) print(y.x)"),
                ("E172", "mut x = Cell { x: 0 } let y = mut x set(dyn(Set, mut x), 1) print(y.x)")):
            with self.subTest(body=body):
                self.reject("fn main() { " + body + " }", code)

    def test_sibling_checks_precede_implicit_reads_and_constant_folding(self):
        prefix = "fn last(n: i32, s: mut dyn Set) { set(mut s, n) }\n"
        for code, body in (
                ("E172", "let y = ref x.x last(y + 1, dyn(Set, mut x))"),
                ("E172", "let y = mut x.x last(y + 1, dyn(Set, mut x))"),
                ("E171", "last(~-1, dyn(Set, mut x))"),
                ("E171", "set(dyn(Set, mut x), ~-1)"),
                ("E171", "last(x.x, dyn(Set, mut x))")):
            with self.subTest(body=body):
                self.reject(prefix + "fn main() { mut x = Cell { x: 0 } " + body + " }", code)
        self.reject(prefix + "fn relay(s: mut dyn Set) { last(~-1, mut s) } fn main() {}", "E171")

    def test_callback_cannot_disappear_beside_exclusive_loan(self):
        prefix = """fn one() -> i32 { return 1 }
fn apply(s: mut dyn Set, f: ref fn() -> i32) { let n = f() set(mut s, n) }
"""
        for callback in ("one", "fn () { return 1 }"):
            with self.subTest(callback=callback):
                self.reject(prefix + "fn main() { mut x = Cell { x: 0 } apply(dyn(Set, mut x), "
                            + callback + ") }", "E171")
        self.reject(prefix + "fn relay(s: mut dyn Set) { apply(mut s, one) } fn main() {}", "E171")

    def test_receiver_modes_and_forwarding(self):
        for code, body in (
                ("E171", "set(s, 1)"),
                ("E171", "set(mut s, 2 * (other(mut s) + 1))"),
                ("E171", "Set.write(mut s, -other(mut s))"),
                ("E228", "Set.write(s, 1)"),
                ("E171", "let leaked = s"),
                ("E171", "print(s.env)"),
                ("E171", "return s"),
                ("E171", "set(mut s, other(mut s))"),
                ("E171", "Set.write(mut s, other(mut s))"),
                ("E171", "invoke(fn [mut s]() { set(mut s, 1) })")):
            with self.subTest(body=body):
                self.reject("""fn other(s: mut dyn Set) -> i32 { set(mut s, 2) return 1 }
fn invoke(f: ref fn()) { f() }
fn test_set(s: mut dyn Set) { """ + body + " } fn main() {}", code)
        self.reject("fn bad(s: ref dyn Set) {} fn main() {}", "E228")
        self.reject("""trait Get { fn read(self: ref Self) -> i32 }
fn exclusive(s: mut dyn Get) {}
fn bad(s: ref dyn Get) { exclusive(mut s) }
fn main() {}""", "E228")

    def test_other_arguments_cannot_hold_an_alias(self):
        for param, arg in (("x: ref Cell", "x"), ("x: mut Cell", "mut x"),
                           ("x: mut dyn Set", "dyn(Set, mut x)")):
            with self.subTest(param=param):
                self.reject("fn pair(s: mut dyn Set, " + param + ") { set(mut s, 1) }\n"
                            "fn main() { mut x = Cell { x: 0 } pair(dyn(Set, mut x), " + arg + ") }", "E171")

    def test_readonly_parameter_cannot_be_upgraded(self):
        self.reject("fn bad(x: ref Cell) { set(dyn(Set, mut x), 1) } fn main() {}", "E110")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_imported_view_and_forwarding(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            library = SETTER.replace("trait Set", "pub trait Set").replace("type Cell", "pub type Cell")
            library = library.replace("fn set(", "pub fn set(")
            (folder / "writer.crk").write_text(library)
            source = folder / "main.crk"
            source.write_text("""import writer.{Set, Cell, set}
fn forward(s: mut dyn Set, n: i32) { set(mut s, n) }
fn main() {
    mut c = Cell { x: 1 }
    forward(dyn(Set, mut c), 8)
    print(c.x)
}
""")
            _, checker, diagnostics, _ = compile_path(source)
            self.assertEqual(diagnostics, [])
            for backend, result in execute_checked(lower(checker), folder, False).items():
                self.assertEqual(result, {"status": "exit:0", "output": b"8\n"}, backend)

    def test_cannot_send_to_task(self):
        self.reject("""fn run() -> task.Error!void {
    mut x = Cell { x: 1 }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let handle = try spawn tasks, set(dyn(Set, mut x), 2)
        try task.join(move handle)
    }
}
fn main() {}""", "E171")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_replacement_and_mutable_alias(self):
        _, _, checker, diagnostics = compile_source(SETTER + """
fn write_out(x: mut Cell) { set(dyn(Set, mut x), 99) }
fn main() {
    mut x = Cell { x: 1 }
    if x.x == 1 {
        let y = mut x
        set(dyn(Set, mut y), 44)
        print(y.x)
    }
    write_out(mut x)
    print(x.x, live_allocations())
}
""")
        self.assertEqual(diagnostics, [])
        with tempfile.TemporaryDirectory() as work:
            for backend, result in execute_checked(lower(checker), Path(work), True).items():
                self.assertEqual(result, {"status": "exit:0", "output": b"44\n99 0\n"}, backend)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_both_receivers_share_methods(self):
        _, checker, diagnostics, _ = compile_path(SOURCE)
        self.assertEqual(diagnostics, [])
        checker.include_tests = False
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                results = execute_checked(lower(checker), Path(work), release)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                for backend, result in results.items():
                    self.assertEqual(result, {"status": "exit:0", "output": b"42\n"}, backend)
                profile = run_main((Path(work) / "direct/module.wasm").read_bytes())
                indirect = sum(f["classes"]["call"] - sum(f["callees"].values())
                               for f in profile["functions"].values())
                self.assertEqual(indirect, 4)
