import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.backend_arena import uses_arena
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import ProgramIR

ROOT = Path(__file__).resolve().parents[1]


class BackendFeatureWalkTests(unittest.TestCase):
    def setUp(self):
        self.token = Token("identifier", "test", 0, 4, 1, 1)

    def function(self, **attrs):
        return Node("function", self.token, attrs=attrs)

    def typed_node(self, ty):
        return Node("literal", self.token, attrs={"type": ty})

    def test_scalar_and_nested_array_types_without_arena_are_false(self):
        ir = ProgramIR(functions={"f": self.function(
            params=[self.typed_node(Ty("i32"))],
            body=[self.typed_node(Ty("array", Ty("array", Ty("u8"))))],
        )})

        self.assertFalse(uses_arena(ir))

    def test_nested_array_element_and_generic_arguments_are_walked(self):
        cases = (
            Ty("array", Ty("array", Ty("Arena"))),
            Ty("Container", args=(Ty("Wrapper", args=(Ty("Allocator"),)),)),
        )
        for ty in cases:
            with self.subTest(ty=ty):
                ir = ProgramIR(functions={"f": self.function(
                    body=[self.typed_node(ty)],
                )})
                self.assertTrue(uses_arena(ir))

    def test_shared_composite_dag_and_context_metadata_are_walked(self):
        shared = {"type": Ty("array", Ty("SystemAllocator"))}
        context_node = Node("context", self.token, attrs={
            "metadata": {"resolved": (shared, shared)},
        })
        ir = ProgramIR(functions={"f": self.function(context=context_node)})

        self.assertTrue(uses_arena(ir))

    def test_exact_runtime_call_names_are_feature_flags(self):
        expected = {
            "arena", "arena_from_slice", "arena_reserve", "arena_remaining",
            "arena_reset", "system_allocator", "allocator_reserve",
            "allocator_bytebuf_with_capacity",
        }
        for name in sorted(expected):
            with self.subTest(name=name):
                callee = Node("name", self.token, name)
                call = Node("call", self.token, children=[callee])
                ir = ProgramIR(functions={"f": self.function(body=[call])})
                self.assertTrue(uses_arena(ir))

        for name in ("arena_other", "allocator_other", "unrelated"):
            with self.subTest(name=name):
                callee = Node("name", self.token, name)
                call = Node("call", self.token, children=[callee])
                ir = ProgramIR(functions={"f": self.function(body=[call])})
                self.assertFalse(uses_arena(ir))


NAMES_ERROR = '''import "base:drop"
import "core:io"
error Error { include io.Error, Late = "late" }
type Job { id: i32 }
impl drop.Drop for Job {
    fn drop(self: mut Self) { closed(self.id) }
}
fn closed(id: i32) { print("closed", id) }
fn twice(n: i32) -> i32 { return n * 2 }
fn apply(f: fn(i32) -> i32, n: i32) -> i32 { return f(n) }
fn work(n: i32) -> Error!i32 {
    let job = Job { id: n }
    if n > 2 { fail Error.Late }
    return apply(twice, job.id)
}
'''
READS_STREAM = '''import "core:host" as core_host
import "core:io"
fn size(input: ref core_host.Stream) -> io.Error!usize {
    mut space = system_allocator()
    let data = try io.read_stream(input, mut space)
    return data.len
}
fn made(n: i32) -> i32 {
    mut space = system_allocator()
    let data = allocator_reserve(mut space, u8, 4) catch return n
    return data.len as i32
}
'''


class ReachedRuntimeTests(unittest.TestCase):
    """Only functions that main, an export or a test reaches choose the runtime."""

    def backends(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            return [make(compile_path(path)[1]) for make in (CBackend, DirectWasmBackend)]

    def test_naming_an_error_keeps_the_plain_runtime(self):
        for root in ('fn main() { print(work(1) catch 0) }\n',
                     'export extern "C" fn job_run() -> i32 { return work(1) catch 0 }\n',
                     'test "work" { assert_eq(try work(1), 2) }\n'):
            for backend in self.backends(NAMES_ERROR + root):
                with self.subTest(root=root, backend=type(backend).__name__):
                    self.assertFalse(backend.arena_enabled)
                    self.assertFalse([name for name in backend.ir.functions if name.endswith("read_stream")])

    def test_a_reached_arena_call_keeps_the_arena_runtime(self):
        for root in ('fn main(host: core_host.Host) { print(size(host.stdin) catch 0) }\n',
                     'export extern "C" fn pick(n: i32) -> i32 { let f = made return f(n) }\n'):
            for backend in self.backends(READS_STREAM + root):
                with self.subTest(root=root, backend=type(backend).__name__):
                    self.assertTrue(backend.arena_enabled)

    LEFT_OUT = {
        "W001": "fn unused(value: [1048576][1048576]i32) {}\n",
        "W001 of a frame": "type Row { data: [60000][60000]u8 }\n"
                           "fn unused(row: Row) -> u8 { let a = row let b = a return a.data[0][0] ^ b.data[0][0] }\n",
        "E720": "fn unused(n: i32) -> i32 { return n + 1 }\n",
    }

    def build(self, source, *options):
        """(error code or None, functions of module.ir.json) of a build."""
        with tempfile.TemporaryDirectory() as directory:
            path, output = Path(directory) / "main.crk", Path(directory) / "out"
            path.write_text(source)
            ran = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(path), "-o", str(output), *options],
                                 capture_output=True, text=True, timeout=300)
            if ran.returncode:
                return re.search(r"\[(\w+)\]", ran.stderr)[1], ran.stderr
            return None, {fn["value"] for fn in json.loads((output / "module.ir.json").read_text())["functions"]}

    def test_functions_left_out_are_still_checked(self):
        native = ("--target", "native", "--native-artifact", "shared", "--no-trap")
        direct = ("--target", "wasm", "--wasm-backend", "direct")
        head = NAMES_ERROR.split("type Job")[0] + 'export extern "C" fn one() -> i32 { return 1 }\n'
        for name, options in (("W001", direct), ("W001 of a frame", direct),
                              ("E720", (*direct, "--no-trap")), ("E720", native)):
            with self.subTest(name=name, options=options):
                code, text = self.build(head + self.LEFT_OUT[name], *options)
                self.assertEqual(code, name[:4], text)

    def test_the_typed_program_lists_functions_left_out(self):
        for options in (("--target", "native", "--native-artifact", "exe"), ("--target", "wasm"),
                        ("--target", "wasm", "--wasm-backend", "direct")):
            with self.subTest(options=options):
                code, names = self.build(NAMES_ERROR + "fn unused() {}\nfn main() { print(work(1) catch 0) }\n", *options)
                self.assertIsNone(code, names)
                self.assertLessEqual({"main", "work", "unused"}, names)
                self.assertTrue([name for name in names if name.endswith("read_stream")])

    def test_a_program_without_a_root_keeps_every_function(self):
        for backend in self.backends(NAMES_ERROR):
            self.assertTrue(backend.arena_enabled)
            self.assertIn("twice", backend.ir.functions)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_dropped_functions_change_no_result(self):
        # A Drop body, a function value and the float formatter have no call in the source.
        source = NAMES_ERROR + '''test "same" {
    assert_eq(try work(2), 4)
    assert_eq(work(3) catch -1, -1)
    print(1.5, 0.1 as f32)
}
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            ran = subprocess.run([sys.executable, str(ROOT / "crank"), "test", "--backend", "all", str(path)],
                                 capture_output=True, text=True, timeout=300)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("closed 2\nclosed 3\n1.5 0.1\n"), 4, ran.stdout)


if __name__ == "__main__":
    unittest.main()
