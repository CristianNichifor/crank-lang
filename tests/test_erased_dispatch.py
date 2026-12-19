"""Opt-in erased receiver dispatch across all execution backends."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from tools.checks.fuzz_differential import execute_checked, interpret
from tools.profiling.wasm_instruction_profile import run_main


SOURCE = Path(__file__).parent / "fixtures" / "borrowed-dispatch.crk"


def program(path=SOURCE):
    _, checker, diagnostics, _ = compile_path(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker, borrowed_dispatch=BorrowedDispatch("Track", ("Counter", "Ledger")))


class ErasedDispatchTests(unittest.TestCase):
    def test_helpers_are_absent_from_the_source_namespace(self):
        for name in ("__borrow_route_0", "__borrow_thunk_Counter_0"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as work:
                source = Path(work) / "main.crk"
                source.write_text(SOURCE.read_text().replace("print(live_allocations())", f"let f = {name}"))
                with self.assertRaises(Fault):
                    program(source)

    def test_checked_loans(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "main.crk"
            source.write_text(SOURCE.read_text().replace("Track.add(mut x,", "Track.add(ref x,"))
            with self.assertRaises(Fault) as caught:
                program(source)
            self.assertEqual(caught.exception.diagnostic.code, "E111")

    def test_inherited_default_uses_concrete_implementation(self):
        src = """
trait Base { fn limit(self: ref Self) -> i32 { return 100 } }
trait Track: Base { fn add(self: mut Self) }
type Counter { value: i32 }
type Ledger { value: i32 }
impl Base for Counter {}
impl Base for Ledger { fn limit(self: ref Self) -> i32 { return self.value } }
impl Track for Counter { fn add(self: mut Self) { self.value += 1 } }
impl Track for Ledger { fn add(self: mut Self) { self.value += 2 } }
fn main() {
    mut xs = [2]Ledger { repeat Ledger { value: 3 } }
    let y = Counter { value: 1 }
    Track.add(mut xs[1])
    print(Base.limit(ref xs[1]), Base.limit(ref y), xs[0].value)
}
"""
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "main.crk"
            source.write_text(src)
            ir = program(source)
            self.assertEqual(interpret(ir, b""), {"status": "exit:0", "output": b"5 100 3\n"})
            self.assertEqual(len([n for n in ir.functions if n.startswith("__borrow_route_")]), 2)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_fallible_indirect_results(self):
        # Both records mutate before failure. The default methods also cover
        # inner failure, outer failure and success through the same slot.
        output = (b"4294967299 108\nWrite.Negative\n0\n4294967292 108 2\n"
                  b"2 0\n-1 11\n-2 -3 5\nWrite.Full\n0 0 0\n0\n")
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                ir = program(SOURCE.with_name("borrowed-dispatch-errors.crk"))
                for i, payload in enumerate(("i64", "f64", "void", "i32", "error")):
                    route = ir.functions[f"__borrow_route_{i}"]
                    result = route.attrs["return"]
                    self.assertEqual((result.name, result.elem.name), ("error", payload))
                    self.assertEqual(route.attrs["params"][0].attrs["type"].elem, result)
                results = execute_checked(ir, Path(work), release)
                profile = run_main((Path(work) / "direct/module.wasm").read_bytes())
                self.assert_dispatch(results, profile, output, [2, 2, 2, 3, 4])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_one_address_per_receiver(self):
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                ir = program()
                for i, args in enumerate((["i32"], [], [])):
                    for name in ("Counter", "Ledger"):
                        params = ir.functions[f"__borrow_thunk_{name}_{i}"].attrs["params"]
                        self.assertEqual([p.attrs["type"].name for p in params], ["EnvPtr", *args])
                cases = {
                    b"0": b"3\n11\n5\n17\n5 24 2\n0 0 0 0\n0\n",
                    b"1": b"9\n4\n13\n7\n7 20 2\n0 0 0 0\n0\n",
                }
                for index, (data, output) in enumerate(cases.items()):
                    results = execute_checked(ir, Path(work), release, stdin=data, reuse_build=index > 0)
                    profile = run_main((Path(work) / "direct/module.wasm").read_bytes(), data)
                    self.assert_dispatch(results, profile, output, [2, 2, 4])

    def assert_dispatch(self, results, profile, output, calls):
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        for backend, result in results.items():
            self.assertEqual(result, {"status": "exit:0", "output": output}, backend)
        self.assertEqual(profile["stdout"], output)
        # Direct calls are recorded separately by callee. Each slot has
        # one common indirect site for both layouts.
        indirect = sorted(f["classes"]["call"] - sum(f["callees"].values())
                          for f in profile["functions"].values())
        self.assertEqual([n for n in indirect if n], calls)
