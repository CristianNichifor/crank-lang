"""Distinct types: nominal identity in the checker, erased before IR (SPEC.md, Distinct types)."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests/pass/distinct-types/main.crk"
EXPECTED = ["252", "5.0", "-8", "8"]
REJECTS = {
    "distinct-implicit-wrap.crk": "E400",
    "distinct-implicit-unwrap.crk": "E400",
    "distinct-mixed-types.crk": "E400",
    "distinct-literal.crk": "E400",
    "distinct-cast.crk": "E400",
    "distinct-record-literal.crk": "E400",
    "distinct-base-view.crk": "E402",
    "distinct-base-error.crk": "E402",
    "distinct-list-not-exported.crk": "E403",
    "distinct-list-base-mut.crk": "E403",
    "distinct-arithmetic.crk": "E404",
    "distinct-equality.crk": "E404",
    "distinct-index.crk": "E404",
    "distinct-print.crk": "E405",
    "distinct-cycle.crk": "E709",
    "distinct-equal-from-fields.crk": "E220",
}
HEADER = "distinct type UserId = u64\nenum Kind { A, B }\ndistinct type Tag = Kind\n"


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


def first_code(source):
    return [d.code for d in compile_source(source)[3]][:1]


class DistinctTypeTests(unittest.TestCase):
    def test_reject_fixtures_report_their_code(self):
        for name, code in REJECTS.items():
            with self.subTest(name):
                path = ROOT / "tests/reject" / name
                self.assertEqual(path.read_text().splitlines()[0], f"// expect: {code}")
                self.assertEqual(first_code(path.read_text()), [code])

    def test_inline_rejects(self):
        cases = {
            "error Error { Failed }\nfn f() -> Error!UserId { return 5 }": "E400",
            "error Error { Failed }\nfn f(r: Error!UserId) -> UserId { return r catch 0 }": "E400",
            "fn f(a: UserId, b: UserId) -> bool { return a < b }": "E404",
            "fn f(a: UserId) -> UserId { return -a }": "E404",
            "fn f(ids: [2]UserId) { for id in ids[0] { } }": "E404",
            "fn f(t: Tag) -> i32 { match t {\n Kind.A { return 1 }\n Kind.B { return 2 }\n }\n}": "E404",
            "fn f(a: UserId) { assert_equal(a, a) }": "E405",
            "fn f(a: UserId) -> u64 { return UserId.peek(a) }": "E108",
            "fn f(a: UserId) -> u64 { return id(UserId.base(a)) }\nfn id(v: ref u64) -> u64 { return v }": "E108",
        }
        for body, code in cases.items():
            with self.subTest(body):
                self.assertEqual(first_code(HEADER + body + "\nfn main() {}\n"), [code])

    def test_from_fields_names_the_missing_fields_and_what_to_write(self):
        def first(source): return compile_source(source)[3][0]
        for base in ("u32", "bool"):
            with self.subTest(base=base):
                fault = first(f"distinct type NodeId = {base}\nimpl Equal for NodeId from fields\nfn main() {{}}")
                self.assertEqual((fault.code, fault.message), ("E220", "impl Equal for NodeId from fields needs a record or enum; "
                                                                       "the distinct type NodeId has no fields"))
                written = fault.hint.removeprefix("Write ")
                self.assertTrue(written.startswith("fn same("), fault.hint)
                # What the help says compiles, for two types over one base as well.
                other = written.replace("NodeId", "EdgeId").replace("same", "same_edge")
                self.assertEqual(compile_source(f"distinct type NodeId = {base}\ndistinct type EdgeId = {base}\n{written}\n{other}")[3], [])
        fault = first("type P { a: u32 }\ndistinct type Wrapped = P\nimpl Equal for Wrapped from fields")
        self.assertEqual((fault.code, fault.hint), ("E220", "Write a function that reads the base with "
                                                            "Wrapped.unwrap(value) or Wrapped.base(ref value)."))

    def test_a_distinct_field_is_compared_by_hand(self):
        for owner in ("type R { id: UserId, n: u32 }", "type R { ids: [2]UserId }", "enum R { None, Some(UserId) }", "enum R { None, Some { id: UserId } }"):
            with self.subTest(owner):
                fault = compile_source(HEADER + owner + "\nimpl Equal for R from fields")[3][0]
                self.assertEqual(fault.code, "E237")
                self.assertTrue(fault.message.endswith("which does not implement Equal; write equal() for R by hand"), fault.message)
        by_hand = ("type R { id: UserId, n: u32 }\nimpl Equal for R { fn equal(self: ref Self, other: ref Self) -> bool "
                   "{ return UserId.unwrap(self.id) == UserId.unwrap(other.id) and self.n == other.n } }\n"
                   "fn f(a: R, b: R) -> bool { return a == b }")
        self.assertEqual(compile_source(HEADER + by_hand)[3], [])

    def test_unexported_operation_is_private(self):
        for folder in ("distinct-private-wrap", "distinct-private-zeros"):
            with self.subTest(folder):
                checked = run(sys.executable, "crank", "check", ROOT / "tests/reject" / folder / "main.crk")
                self.assertIn("error[E401]", checked.stdout + checked.stderr)

    def test_erased_before_lowering(self):
        program, _, checker, diagnostics = compile_source(
            HEADER + "fn next(id: UserId) -> UserId { return UserId.wrap(UserId.unwrap(id) + 1) }\n"
            "fn main() { print(UserId.unwrap(next(UserId.wrap(1)))) }\n")
        self.assertEqual(diagnostics, [])
        self.assertNotIn("UserId", checker.records)
        self.assertNotIn("Tag", checker.records)
        self.assertEqual([n.value for n in program.children if n.kind == "type"], [])
        dumped = str(program.dump())
        self.assertNotIn("UserId", dumped)
        self.assertNotIn("distinct_operation", dumped)

    def test_without_distinct_nothing_changes(self):
        plain = "fn next(id: u64) -> u64 { return id + 1 }\nfn main() { print(next(1)) }\n"
        program, _, checker, diagnostics = compile_source(plain)
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.distinct, {})

    def test_interpreter_runs_tests(self):
        tested = run(sys.executable, "crank", "test", FIXTURE)
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        self.assertIn("2/2 tests passed", tested.stdout)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixture_agrees_on_four_backends(self):
        interpreter = run(sys.executable, "crank", "run", FIXTURE)
        self.assertEqual(interpreter.returncode, 0, interpreter.stdout + interpreter.stderr)
        self.assertEqual(interpreter.stdout.splitlines()[:4], EXPECTED)
        with tempfile.TemporaryDirectory() as temp:
            for label, flags in (("native", ["--target", "native"]),
                                 ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                 ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                with self.subTest(label):
                    out = Path(temp) / label
                    built = run(sys.executable, "crank", "build", *flags, "-o", out, FIXTURE)
                    self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                    ran = run(out / host_target().program_name) if label == "native" else run("node", "runtime/js/wasm-call.mjs", out, "__run")
                    self.assertEqual(ran.returncode, 0, label + ran.stderr)
                    self.assertEqual(ran.stdout.split(), EXPECTED)
                    if label != "direct-wasm":
                        emitted = (out / "module.c").read_text()
                        self.assertNotIn("UserId", emitted)
                        self.assertNotIn("Packet", emitted)


if __name__ == "__main__":
    unittest.main()
