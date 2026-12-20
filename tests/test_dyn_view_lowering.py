"""Shared dynamic dispatch sites selected at run time without build flags."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.checks.fuzz_differential import execute_checked
from tools.profiling.wasm_instruction_profile import run_main


SOURCE = Path(__file__).parent / "pass" / "dyn-view.crk"


class DynViewLoweringTests(unittest.TestCase):
    def checked(self, source=SOURCE):
        _, checker, diagnostics, _ = compile_path(source)
        self.assertEqual(diagnostics, [])
        checker.include_tests = False
        return lower(checker)

    def test_one_shared_body_and_distinct_adapters(self):
        ir = self.checked()
        self.assertEqual([name for name in ir.functions if name.startswith("evaluate")], ["evaluate"])
        view = ir.records["dyn$Scale"]
        env, code = [field.attrs["type"] for field in view.children]
        self.assertEqual(env.name, "EnvPtr")
        self.assertEqual([t.name for t in code.args], ["EnvPtr", "i32"])
        self.assertEqual(code.elem.name, "i32")
        self.assertEqual({name for name in ir.functions if name.endswith("$entry")},
                         {"dyn$Scale$make$Product$entry", "dyn$Scale$make$Offset$entry"})

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_void_method_and_mutation_between_loans(self):
        _, _, checker, diagnostics = compile_source("""
trait Emit { fn echo(self: ref Self) }
type Message { value: i32 }
impl Emit for Message { fn echo(self: ref Self) { print(self.value) } }
fn show(v: ref dyn Emit) { Emit.echo(v) }
fn main() {
    mut v = Message { value: 10 }
    show(dyn(Emit, ref v))
    v.value += 1
    show(dyn(Emit, ref v))
}
""")
        self.assertEqual(diagnostics, [])
        with tempfile.TemporaryDirectory() as work:
            for backend, result in execute_checked(lower(checker), Path(work), False).items():
                self.assertEqual(result, {"status": "exit:0", "output": b"10\n11\n"}, backend)

    def test_diamond_has_one_typed_slot_per_declaring_method(self):
        ir = self.checked(SOURCE.with_name("dyn-methods.crk"))
        view = ir.records["dyn$Measure"]
        self.assertEqual(view.attrs["dyn_methods"], (("Count", "get"), ("Shift", "apply"),
                                                    ("Check", "apply"), ("Measure", "scale")))
        table = ir.records["dyn$Measure$table"]
        slots = [field.attrs["type"] for field in table.children]
        self.assertEqual([(tuple(arg.name for arg in ty.args), ty.elem.name) for ty in slots],
                         [(("EnvPtr",), "i32"), (("EnvPtr", "i32"), "i32"),
                          (("EnvPtr", "i64"), "bool"), (("EnvPtr",), "f64")])
        self.assertEqual(sum(name.startswith("dyn$Measure$call") for name in ir.functions), 4)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_multi_method_views(self):
        self.check_binary(SOURCE.with_name("dyn-methods.crk"), "dyn$Measure", 4,
                          ((b"p", b"28 0\n"), (b"x", b"23 0\n")))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_two_layouts_same_binary(self):
        self.check_binary(SOURCE, "dyn$Scale", 1, ((b"p", b"21 0\n"), (b"x", b"25 0\n")))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_typed_slots_dispatch_defaults_and_generic_overrides(self):
        generic = """error Read { Empty }
trait Inspect { fn get(self: ref Self) -> Read!i32 { return 100 } }
type Box(comptime U: Type) { value: U, n: i32 }
impl(comptime T: Type) Inspect for Box(T) {
    fn get(self: ref Self) -> Read!i32 {
        if self.n == 0 { fail Read.Empty }
        return self.n
    }
}
type Default { n: i32 }
impl Inspect for Default {}
fn probe(s: ref dyn Inspect) -> Read!i32 { return Inspect.get(s) }
fn main() {
    let c = Box(i64) { value: 55, n: 12 }
    let b = Box(i32) { value: 2, n: 0 }
    let d = Default { n: 1 }
    print(probe(dyn(Inspect, ref c)) catch -2)
    print(probe(dyn(Inspect, ref b)) catch -2)
    print(probe(dyn(Inspect, ref d)) catch -2)
}
"""
        _, _, checker, diagnostics = compile_source(generic)
        self.assertEqual(diagnostics, [])
        cases = [(lower(checker), b"12\n-2\n100\n"),
                 (self.checked(SOURCE.with_name("dyn-fallible.crk")), b"5\n25\n-2\n-3\n-3\n-7 0\n")]
        for ir, expected in cases:
            entries = [fn for name, fn in ir.functions.items() if "$entry" in name]
            self.assertTrue(entries)
            self.assertTrue(all(fn.attrs.get("indirect_target") for fn in entries))
            for release in (False, True):
                with self.subTest(release=release, expected=expected), tempfile.TemporaryDirectory() as work:
                    results = execute_checked(ir, Path(work), release)
                    self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                    for backend, result in results.items():
                        self.assertEqual(result, {"status": "exit:0", "output": expected}, backend)

    def check_binary(self, source, view_name, methods, cases):
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                folder = Path(work)
                ir = self.checked(source)
                for index, (data, expected) in enumerate(cases):
                    results = execute_checked(ir, folder, release, stdin=data, reuse_build=index > 0)
                    self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                    for backend, result in results.items():
                        self.assertEqual(result, {"status": "exit:0", "output": expected}, backend)
                    profile = run_main((folder / "direct/module.wasm").read_bytes(), data)
                    indirect = sum(f["classes"]["call"] - sum(f["callees"].values())
                                   for f in profile["functions"].values())
                    self.assertEqual(indirect, methods)
                builds = folder / ("release" if release else "debug")
                layouts = json.loads((builds / "module.layouts.json").read_text())["targets"]
                for target, word in (("native64", 8), ("wasm32", 4)):
                    view = layouts[target][view_name]
                    self.assertEqual(view["size"], 2 * word)
                    self.assertEqual([field["offset"] for field in view["fields"]], [0, word])
                    if methods > 1:
                        table = layouts[target][view_name + "$table"]
                        self.assertEqual(table["size"], methods * word)
                        self.assertEqual([field["offset"] for field in table["fields"]],
                                         [i * word for i in range(methods)])
