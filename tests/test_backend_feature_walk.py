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
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports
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

    def test_table_order_and_first_definition_survive_nested_metadata(self):
        from types import SimpleNamespace
        from crank_lang.frontend.frontend import static_tables

        def reference(symbol, value):
            table = SimpleNamespace(symbol=symbol, value=value)
            return Node("static_table", self.token, attrs={"static_table": table})

        root = Node("statement", self.token,
                    children=[reference("a", 3), reference("c", 4)],
                    attrs={"resolved": Ty("i32"), "metadata": {"items": (
                        [reference("b", 1)], reference("a", 2))}})
        self.assertEqual([(t.symbol, t.value) for t in static_tables([root])],
                         [("b", 1), ("a", 2), ("c", 4)])

    def test_address_walk_reaches_fields_and_both_branches(self):
        from crank_lang.semantics.place_addresses import address_taken_bindings

        def borrow(binding):
            name = Node("name", self.token, attrs={"binding": binding})
            return Node("prefix", self.token, "mut", children=[name])

        branch = Node("if", self.token, children=[borrow(1)],
                      attrs={"body": [borrow(2)], "else": [borrow(3)]})
        record = Node("record", self.token, attrs={"fields": {"x": borrow(4)}})
        fn = Node("function", self.token, children=[branch, record])
        for persistent in (False, True):
            self.assertEqual(address_taken_bindings(fn, ProgramIR(), persistent), {1, 2, 3, 4})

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
            "allocator_byte_builder_with_capacity",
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


NAMES_ERROR = '''import "base:cleanup"
import "core:io"
error Error { include io.Error, Late = "late" }
type Job { id: i32 }
impl cleanup.Cleanup for Job {
    fn cleanup(self: mut Self) { closed(self.id) }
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
READS_STREAM = '''import "base:mem"
import "core:host" as core_host
import "core:io"
error Error { include io.Error, include mem.ArenaError }
fn size(input: ref core_host.Stream) -> Error!usize {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let data = try io.read_stream(input, mut space)
    return data.len
}
fn reserved(space: mut Allocator) -> usize {
    let data = buffer.reserve(u8, mut space, 4) catch return 0
    return data.len
}
fn tried(n: i32) -> Error!i32 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    return reserved(mut space) as i32 + n
}
fn made(n: i32) -> i32 { return tried(n) catch 0 }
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
                     'test "work" { assert_equal(try work(1), 2) }\n'):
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

    def test_the_system_heap_alone_keeps_the_plain_runtime(self):
        source = READS_STREAM.replace('    mut heap = system_allocator()\n    mut space = try arena(mut heap, 256)\n', '    mut space = system_allocator()\n')
        self.assertNotIn('arena(', source)
        for backend in self.backends(source + 'fn main() { print(made(1)) }\n'):
            with self.subTest(backend=type(backend).__name__):
                self.assertFalse(backend.arena_enabled)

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
                # Toolchain failures such as unsupported Clang flags have no
                # Crank diagnostic code. Preserve their output for platform CI.
                match = re.search(r"\[(\w+)\]", ran.stderr)
                self.assertIsNotNone(match, f"build exited {ran.returncode}: {ran.stdout}{ran.stderr}")
                return match[1], ran.stderr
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
                # A function of core: that nothing reaches is not even lowered.
                self.assertFalse([name for name in names if name.endswith("read_stream")])

    def test_a_program_without_a_root_keeps_every_function(self):
        for backend in self.backends(NAMES_ERROR):
            # io.read_stream is kept, and reads into the system heap while nothing makes an arena.
            self.assertFalse(backend.arena_enabled)
            self.assertIn("twice", backend.ir.functions)
            self.assertTrue([name for name in backend.ir.functions if name.endswith("read_stream")])

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_dropped_functions_change_no_result(self):
        # A Cleanup body, a function value and the float formatter have no call in the source.
        source = NAMES_ERROR + '''test "same" {
    assert_equal(try work(2), 4)
    assert_equal(work(3) catch -1, -1)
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


# Each program reaches said() in one way only, and prints 7 there. The allocator
# keeps the arena runtime, so only the rule for the module can leave functions out.
SAID = "fn said(n: i32) -> i32 { let _heap = system_allocator() print(n) return n }\n"
ARENA = 'import "base:mem"\nerror Failure { include mem.ArenaError, include task.Error }\n'
WAYS = {
    "direct call": SAID + "fn main() { said(7) }\n",
    "function value in a local": SAID + "fn main() { let f = said f(7) }\n",
    "function value in a record": SAID + '''type Step { run: fn(i32) -> i32 }
fn step() -> Step { return Step { run: said } }
fn main() { let s = step() let f = s.run f(7) }
''',
    "function value passed on": SAID + '''fn twice(f: fn(i32) -> i32, n: i32) -> i32 { return f(n) }
fn main() { twice(said, 7) }
''',
    "task entry": ARENA + SAID + '''fn main() -> Failure!void {
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, said(7)
        assert_equal(try task.join(move a), 7)
    }
}
''',
    "closure": SAID + '''fn apply(f: ref fn(i32) -> i32, n: i32) -> i32 { return f(n) }
fn main() { let more = 3 as i32 apply(fn [copy more](n: i32) -> i32 { return said(n + more) }, 4) }
''',
    "escaping closure": ARENA + SAID + '''type Held { run: own fn(i32) -> i32 }
fn main() -> Failure!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let more = 3 as i32
    let held = Held { run: try closure_in(mut space, fn [copy more](n: i32) -> i32 { return said(n + more) }) }
    let run = ref held.run
    run(4)
}
''',
    "trait method": SAID + '''trait Speak { fn speak(self: ref Self) -> i32 }
type Loud { n: i32 }
impl Speak for Loud { fn speak(self: ref Self) -> i32 { return said(self.n) } }
fn ask(comptime T: Type, one: ref T) -> i32 where T: Speak { return Speak.speak(one) }
fn main() { let loud = Loud { n: 7 } ask(ref loud) }
''',
    "drop body": 'import "base:cleanup"\n' + SAID + '''type Job { id: i32 }
impl cleanup.Cleanup for Job { fn cleanup(self: mut Self) { said(self.id) } }
fn main() { let job = Job { id: 7 } }
''',
}
# core:io comes in whole; unused() names its stream functions, and nothing calls unused().
UNUSED = '''import "core:io"
import "core:host" as unused_host
fn unused(input: ref unused_host.Stream, output: ref unused_host.Stream) {
    mut room = [4]u8 { repeat 0 }
    let count = io.read(input, mut room) catch 0
    io.write_stream(output, room[0..count]) catch {}
}
'''


class DirectModuleTests(unittest.TestCase):
    """A Direct Wasm module holds the functions its entries reach and asks for their host functions only."""

    def module(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            backend = DirectWasmBackend(compile_path(path)[1])
            binary, _ = backend.generate()
        return backend, binary

    def build(self, directory, source, *options):
        path, out = Path(directory) / "main.crk", Path(directory) / "out"
        path.write_text(source)
        built = subprocess.run([sys.executable, str(ROOT / "crank"), "build", "--target", "wasm", "--wasm-backend", "direct",
                                str(path), "-o", str(out), *options], capture_output=True, text=True, timeout=120)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        return out

    def check(self, source):
        alone, _ = self.module(source)
        backend, binary = self.module(UNUSED + source)
        self.assertIn("said", backend.ir.functions)
        self.assertFalse([name for name in backend.ir.functions if name.endswith(("unused", "write_stream"))])
        self.assertTrue(alone.io_imports)
        self.assertEqual(set(backend.io_imports), set(alone.io_imports))
        self.assertNotIn(b"write_error", binary)

    def test_each_way_to_reach_a_function(self):
        for way, source in WAYS.items():
            with self.subTest(way): self.check(source)

    def test_exports_and_tests_are_entries(self):
        self.check(SAID + 'export extern "C" fn say_it(n: i32) -> i32 { return said(n) }\n')
        self.check(SAID + 'test "says" { assert_equal(said(7), 7) }\n')

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_each_way_runs(self):
        for way, source in WAYS.items():
            with self.subTest(way), tempfile.TemporaryDirectory() as directory:
                out = self.build(directory, UNUSED + source)
                ran = subprocess.run(["node", str(ROOT / "runtime/js/wasm-call.mjs"), str(out), "__run"],
                                     capture_output=True, text=True, timeout=120)
                self.assertEqual((ran.returncode, ran.stdout.splitlines()[0]), (0, "7"), ran.stderr)

    def test_a_program_that_reads_stdin_asks_for_nothing_else(self):
        backend, _ = self.module('''import "core:host" as core_host
import "core:io"
fn main(host: core_host.Host) -> i32 {
    mut room = [4]u8 { repeat 0 }
    return (io.read(host.stdin, mut room) catch 0) as i32
}
''')
        self.assertEqual(set(backend.io_imports), {"read"})

    def test_wasi_asks_only_for_the_file_calls_that_are_reached(self):
        source = '''import "core:fs"
import "core:host" as core_host
fn size(anywhere: ref core_host.AnywhereAccess) -> usize {
    mut space = system_allocator()
    let data = fs.read_path(anywhere, mut space, "x") catch return 0
    return data.len
}
'''
        with tempfile.TemporaryDirectory() as directory:
            def asked(main):
                binary = (self.build(directory, source + main, "--wasi") / "module.wasm").read_bytes()
                self.assertEqual({module for module, _ in wasm_imports(binary)}, {WASI_MODULE})
                return {name for _, name in wasm_imports(binary)}
            self.assertNotIn("path_open", asked("fn main() { print(7) }\n"))
            self.assertIn("path_open", asked("fn main(host: core_host.Host) { print(size(host.anywhere)) }\n"))

    def test_the_float_formatter_stays(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = (self.build(directory, UNUSED + "fn main() { print(1.5) }\n") / "module.wasm").read_bytes()
        self.assertNotIn(b"number", binary)
        self.assertNotIn(b"write_error", binary)


if __name__ == "__main__":
    unittest.main()
