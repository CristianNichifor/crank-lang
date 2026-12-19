"""Named shared trait loans stay live through the last use of a local."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.checks.fuzz_differential import execute_checked


SOURCE = Path(__file__).parent / "pass" / "dyn-local.crk"
READ = SOURCE.read_text().split("fn read_twice")[0]

HELPERS = """trait Add { fn inc(self: mut Self) }
impl Add for Counter { fn inc(self: mut Self) { self.value += 1 } }
fn bump(c: mut dyn Add) { Add.inc(mut c) }
fn write(c: mut Counter) { c.value += 1 }
fn show(v: ref dyn Read) { print(Read.get(v)) }
fn pair(v: ref dyn Read, c: mut Counter) { write(mut c) show(v) }
fn invoke(f: ref fn()) { f() }
"""
BIND = "let item: ref dyn Read = dyn(Read, ref first) "


class LocalDynTests(unittest.TestCase):
    def checked(self, source, library=None):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            if library:
                path.with_name("lib.crk").write_text(library)
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                d = diagnostics[0]
                raise Fault(d.code, d.message, d.token, d.hint)
            return lower(checker)

    def rejected(self, body, code):
        with self.assertRaises(Fault) as failed:
            self.checked(READ + HELPERS + "fn main() { mut first = Counter { value: 4 } " + body + " }")
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_live_receiver_cannot_be_written(self):
        for body in (
                "first.value += 1 show(item)",
                "write(mut first) show(item)",
                "bump(dyn(Add, mut first)) show(item)",
                "first = Counter { value: 3 } show(item)",
                "pair(item, mut first)",
                "defer show(item) write(mut first)",
                "let a = mut first show(item) print(a.value)",
                "mut i = 0 while i < 10 { show(item) write(mut first) i += 1 }"):
            with self.subTest(body=body):
                self.rejected(BIND + body, "E172")

    def test_local_requires_direct_shared_constructor(self):
        for body in ("mut item: ref dyn Read = dyn(Read, ref first)",
                     "let item: mut dyn Read = dyn(Read, mut first)",
                     "let item: ref dyn Read = dyn(Read, mut first)",
                     "let item: ref dyn Read = dyn(Read, ref first.value)",
                     BIND + "let another: ref dyn Read = item"):
            with self.subTest(body=body):
                self.rejected(body, "E171")

    def test_cannot_escape_or_inspect(self):
        for body in ("let copied = item", "let alias = ref item", "let moved = move item",
                     "print(item.env)", "return item",
                     "invoke(fn [ref item]() { show(item) })",
                     "invoke(fn [copy item]() { show(item) })"):
            with self.subTest(body=body):
                self.rejected(BIND + body, "E171")

    def test_cannot_send_to_task(self):
        with self.assertRaises(Fault) as failed:
            self.checked(READ + HELPERS + """fn run() -> task.Error!void {
    let first = Counter { value: 4 }
    let item: ref dyn Read = dyn(Read, ref first)
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let handle = try spawn tasks, show(item)
        try task.join(move handle)
    }
}
fn main() {}
""")
        self.assertEqual(failed.exception.diagnostic.code, "E171", failed.exception.diagnostic)

    def test_imported_local_without_any_dyn_parameter(self):
        library = READ.replace("trait Read", "pub trait Read").replace("type Counter", "pub type Counter")
        self.checked("""import lib.{Counter, Read}
fn main() {
    let c = Counter { value: 7 }
    let item: ref dyn Read = dyn(Read, ref c)
    print(Read.get(item))
}""", library)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_forward_and_release_after_last_use(self):
        _, checker, diagnostics, _ = compile_path(SOURCE)
        self.assertEqual(diagnostics, [])
        checker.include_tests = False
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                results = execute_checked(lower(checker), Path(work), release)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                for backend, result in results.items():
                    self.assertEqual(result, {"status": "exit:0", "output": b"17 0\n"}, backend)
