"""Debug builds name the trap code and source line on every backend; release text is unchanged."""
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked, command
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter import runtime
from crank_lang.interpreter.runtime import CALL_DEPTH, Interpreter
from crank_lang.tooling.alloc_profile import ProfilingInterpreter
from crank_lang.tooling.coverage import CoverageInterpreter, Sites

WIDE_ARGUMENTS = """fn deep(a: [200]i32, n: i32) -> i32 {
    if n == 0 { return a[7] }
    mut b = a
    b[7] = a[7] + n
    return deep(b, n - 1) + b[3]
}

fn main() {
    let a = [200]i32 { repeat 1 }
    print(deep(a, 20))
}
"""
TRAP_CODES = (0xC000001D, 0x80000003) if sys.platform == "win32" else (-signal.SIGILL, -signal.SIGTRAP)
WASM_CALL = ["node", ROOT / "runtime/js/wasm-call.mjs"]
REPORT = re.compile(r"^(.*:\d+:\d+): error\[(R\d+)\]: (.*)$", re.M)

RECURSION = """fn down(n: i32) -> i32 {
    if n == 0 { return 0 }
    return down(n - 1) + 1
}

fn main() {
    print("start")
    print(down(DEPTH))
}
"""

# One call is some forty Python frames of the interpreter; TERMS makes it as many as wanted.
NESTED_RECURSION = """fn down(n: u32) -> u32 {
    if n == 0 { return 0 }
    if n > 0 { while true { for at in 0..1 { match n {
        0 { return 0 }
        _ { if n > 0 { return TERMS } }
    } } } }
    return 0
}

fn main() { print(down(DEPTH)) }

test "nested" { assert_equal(down(DEPTH), TOTAL) }
"""

# A debug Clang frame of deep has 880 bytes, one of Direct Wasm 272.
OWNED_RECURSION = """import "base:mem"
fn deep(n: u32, name: []u8) -> mem.Error!Buffer(u8) {
    mut heap = system_allocator()
    mut text = try buffer.reserve(u8, mut heap, 8)
    try buffer.append(mut text, "a")
    if n > 0 {
        let next = try deep(n - 1, text)
        try buffer.append(mut text, next)
    }
    return move text
}

fn main() -> mem.Error!void {
    print((try deep(DEPTH, "a")).len)
}
"""

WORKER_RECURSION = """import "base:mem"
error Error { include task.Error, include mem.Error }

fn down(n: i32) -> i32 {
    if n == 0 { return 0 }
    return down(n - 1) + 1
}
fn long(total: mut i64) { for i in 0..400000000 { total += (i % 7) as i64 } }
fn deep(total: mut i64) { total += down(100000000) as i64 }

fn main(host: Host) -> Error!void {
    print("start")
    mut first: i64 = 0
    mut second: i64 = 0
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, long(mut first)
        let b = try spawn tasks, deep(mut second)
    }
    print(first + second)
}
"""


class InterpreterDepthTests(unittest.TestCase):
    def run_depth(self, depth):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text(RECURSION.replace("DEPTH", str(depth)))
            lines = []
            interpreter = Interpreter(checked(source), lines.append)
            frames = sys.getrecursionlimit()
            try: interpreter.run()
            finally: self.assertEqual((sys.getrecursionlimit(), interpreter.depth), (frames, 0))
            return lines

    def test_limit_is_a_thousand_calls(self):
        # main and down(0) are calls too.
        self.assertEqual(self.run_depth(CALL_DEPTH - 2), ["start", str(CALL_DEPTH - 2)])
        with self.assertRaises(Fault) as raised:
            self.run_depth(CALL_DEPTH - 1)
        self.assertEqual(raised.exception.diagnostic.code, "R011")


class NestedCallDepthTests(unittest.TestCase):
    """The depth holds for any body, on a small thread stack and in every kind of interpreter."""
    STEPS = 50_000_000

    def program(self, depth, terms=5):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "main.crk"
        body = "1 + (" * terms + "down(n - 1)" + ")" * terms
        source.write_text(NESTED_RECURSION.replace("TERMS", body).replace("DEPTH", str(depth)).replace("TOTAL", str(depth * terms)),
                          encoding="utf-8")
        return source

    def on_small_stack(self, action):
        """The answer of action on a thread with 512 KiB, as macOS gives one; Windows gives 1 MiB."""
        answers = []
        def body():
            try: answers.append(action())
            except BaseException as error: answers.append(error)
        before = threading.stack_size(512 * 1024)
        try:
            worker = threading.Thread(target=body)
            worker.start()
        finally: threading.stack_size(before)
        worker.join()
        return answers[0]

    def machine(self, kind, ir):
        lines = []
        vm = kind(ir, lines.append, self.STEPS)
        if kind is CoverageInterpreter: vm.sites = Sites(ir)
        return vm, lines

    def test_a_nested_body_reaches_the_promised_depth(self):
        for terms in (5, 60):
            ir = checked(self.program(CALL_DEPTH - 2, terms))
            for kind in (Interpreter, CoverageInterpreter, ProfilingInterpreter):
                with self.subTest(terms=terms, kind=kind.__name__):
                    vm, lines = self.machine(kind, ir)
                    frames = sys.getrecursionlimit()
                    self.assertIsNone(self.on_small_stack(vm.run))
                    self.assertEqual((lines, vm.depth, sys.getrecursionlimit()), ([str((CALL_DEPTH - 2) * terms)], 0, frames))

    def test_one_call_more_is_r011_with_its_place(self):
        source = self.program(CALL_DEPTH - 1)
        ir = checked(source)
        for kind in (Interpreter, CoverageInterpreter, ProfilingInterpreter):
            with self.subTest(kind.__name__):
                fault = self.on_small_stack(self.machine(kind, ir)[0].run)
                self.assertIsInstance(fault, Fault)
                diagnostic = fault.diagnostic
                self.assertEqual((diagnostic.code, diagnostic.message, diagnostic.token.line, diagnostic.token.col),
                                 ("R011", f"Call depth exceeded ({CALL_DEPTH})", 1, 1))

    def test_running_out_of_frames_is_r011_with_its_place(self):
        vm, _ = self.machine(Interpreter, checked(self.program(CALL_DEPTH - 2)))
        frames = sys.getrecursionlimit()
        with patch.object(runtime, "PROGRAM_FRAMES", 5000):
            with self.assertRaises(Fault) as raised: vm.run()
        diagnostic = raised.exception.diagnostic
        self.assertEqual((diagnostic.code, diagnostic.message, diagnostic.token.line), ("R011", "Call stack exhausted", 1))
        self.assertEqual((vm.depth, sys.getrecursionlimit()), (0, frames))

    def test_the_commands_reach_the_depth(self):
        source = self.program(CALL_DEPTH - 2)
        steps = ["--steps", str(self.STEPS)]
        for words, expected in ((["run"], str((CALL_DEPTH - 2) * 5)), (["test"], "1/1 tests passed"), (["test", "--coverage"], "1/1 tests passed")):
            with self.subTest(words):
                done = command([sys.executable, ROOT / "crank.py", words[0], source, *words[1:], *steps], timeout=180)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(expected, done.stdout.decode().splitlines())

    def test_programs_on_two_threads_leave_the_frame_limit(self):
        ir, frames = checked(self.program(200)), sys.getrecursionlimit()
        machines = [self.machine(Interpreter, ir) for _ in range(2)]
        workers = [threading.Thread(target=vm.run) for vm, _ in machines]
        for worker in workers: worker.start()
        for worker in workers: worker.join()
        self.assertEqual([lines for _, lines in machines], [["1000"]] * 2)
        self.assertEqual(sys.getrecursionlimit(), frames)


@unittest.skipUnless(shutil.which("clang"), "Clang required for native builds")
class TrapReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()

    def program(self, text, **options):
        source = self.directory / "main.crk"
        source.write_text(text)
        return self.build(source, **options)

    def build(self, source, **options):
        output = self.directory / Path(source).stem / ("release" if options.get("optimize") else "debug")
        build(checked(source), output, target="native", native_artifact="exe", **options)
        return output

    def interpreted(self, source):
        with self.assertRaises(Fault) as raised:
            Interpreter(checked(source), lambda _: None).run()
        token = raised.exception.diagnostic.token
        return f"{token.file}:{token.line}:{token.col}", raised.exception.diagnostic.code

    def wasm_modules(self, source, **options):
        """(backend, directory) of a debug build on each Wasm backend."""
        clang, direct = (self.directory / Path(source).stem / name for name in ("clang", "direct"))
        build(checked(source), clang, target="wasm", **options)
        build_direct(checked(source), direct, trap_reports=True, **options)
        return [("clang", clang), ("direct", direct)]

    def test_every_trap_fixture_reports_the_interpreter_site(self):
        for source in sorted((ROOT / "tests" / "trap").glob("*.crk")):
            expected = [self.interpreted(source)]
            with self.subTest(source=source.name, backend="native"):
                run = command([self.build(source) / host_target().program_name])
                self.assertIn(run.returncode, TRAP_CODES)
                reports = REPORT.findall(run.stderr.decode())
                self.assertEqual([report[:2] for report in reports], expected, run.stderr)
            if not shutil.which("node"): continue
            for backend, directory in self.wasm_modules(source):
                with self.subTest(source=source.name, backend=backend):
                    run = command([*WASM_CALL, directory, "__run"])
                    self.assertEqual(run.returncode, 1)
                    reports = REPORT.findall(run.stderr.decode())
                    self.assertEqual([report[:2] for report in reports], expected, run.stderr)
                    self.assertNotIn(b"unreachable", run.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_wasm_stack_overflow_is_r011(self):
        source = self.directory / "deep.crk"
        source.write_text(RECURSION.replace("DEPTH", "100000000"))
        for backend, directory in self.wasm_modules(source):
            with self.subTest(backend=backend):
                run = command([*WASM_CALL, directory, "__run"])
                # Direct Wasm names the function that overflowed, as a native debug build does.
                place = f"{source}:1:1: ".encode() if backend == "direct" else b""
                self.assertEqual((run.returncode, run.stdout, run.stderr),
                                 (1, b"start\n", place + b"error[R011]: Stack overflow\n"))
        # A release module reports R011 too, but names no source.
        release = self.directory / "deep-release"
        build_direct(checked(source), release)
        run = command([*WASM_CALL, release, "__run"])
        self.assertEqual((run.returncode, run.stdout, run.stderr), (1, b"start\n", b"error[R011]: Stack overflow\n"))

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_both_wasm_backends_share_one_stack_depth_band(self):
        # Both stacks are 64 KiB here: a few calls passing [200]i32 by value fit on each,
        # and enough of them end with R011 on each (safety review, finding 5).
        for calls, expected in ((5, (0, b"21\n", b"")), (200, (1, b"", b"error[R011]: Stack overflow\n"))):
            source = self.directory / f"wide{calls}.crk"
            source.write_text(WIDE_ARGUMENTS.replace("deep(a, 20)", f"deep(a, {calls})"))
            for backend, directory in self.wasm_modules(source):
                with self.subTest(calls=calls, backend=backend):
                    run = command([*WASM_CALL, directory, "__run"])
                    # Direct Wasm names the function that overflowed.
                    place = f"{source}:1:1: ".encode() if backend == "direct" and expected[2] else b""
                    self.assertEqual((run.returncode, run.stdout, run.stderr), (*expected[:2], place + expected[2]))

    def test_a_debug_clang_module_has_a_larger_stack_only_for_recursion(self):
        from crank_lang.backends.shared.resource_profile import wasm_initial_pages
        def pages(text, **options):
            source = self.directory / "pages.crk"
            source.write_text(text)
            build(checked(source), self.directory / "pages", target="wasm", **options)
            return wasm_initial_pages((self.directory / "pages/module.wasm").read_bytes())
        owned = OWNED_RECURSION.replace("DEPTH", "10")
        # The same function without the call to itself.
        flat = owned.replace("try deep(n - 1, text)", "try clone(mut heap, text)")
        self.assertEqual(pages(flat), 2)
        self.assertEqual(pages(owned), 9)
        self.assertEqual(pages(owned, optimize=True), 2)
        # One page more for the bytes of the limit. Two pages hold the stack and the data.
        self.assertEqual(pages(owned, memory_limit=32768), 3)
        self.assertEqual(pages(owned, wasm_memory_pages=4), 4)
        # The recursion of a sort is shallow, and that of config.parse counts only when it is called.
        self.assertEqual(pages('import "core:sort"\nfn main() {\n    mut values = [3]i32 { 3, 1, 2 }\n'
                               '    sort.unstable(i32, mut values)\n    print(values)\n}\n'), 2)
        self.assertEqual(pages('import "core:config"\nfn main() { print(1) }\n'), 2)
        # Frames as small as these fill the engine's stack first.
        self.assertEqual(pages(RECURSION.replace("DEPTH", "10")), 2)

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_recursion_with_owners_is_as_deep_in_a_debug_clang_module(self):
        for calls, expected in ((120, (0, b"121\n", b"")), (100000, (1, b"", b"error[R011]: Stack overflow\n"))):
            source = self.directory / f"owned{calls}.crk"
            source.write_text(OWNED_RECURSION.replace("DEPTH", str(calls)))
            for backend, directory in self.wasm_modules(source):
                with self.subTest(calls=calls, backend=backend):
                    run = command([*WASM_CALL, directory, "__run"])
                    place = f"{source}:2:1: ".encode() if backend == "direct" and expected[2] else b""
                    self.assertEqual((run.returncode, run.stdout, run.stderr), (*expected[:2], place + expected[2]))

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_release_clang_wasm_stack_overflow_is_r011(self):
        # Frames of 800 bytes fill the C stack in linear memory long before the engine's.
        source = self.directory / "wide.crk"
        source.write_text(WIDE_ARGUMENTS.replace("b[7] = a[7] + n", "b[7] = n % 5")
                          .replace("+ b[3]", "% 7 + b[3]").replace("deep(a, 20)", "deep(a, 100000000)"))
        output = self.directory / "release"
        build(checked(source), output, target="wasm", optimize=True)
        run = command([*WASM_CALL, output, "__run"])
        self.assertEqual((run.returncode, run.stdout, run.stderr), (1, b"", b"error[R011]: Stack overflow\n"))

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_engine_stack_exhaustion_is_r011(self):
        # No frame in linear memory: only the engine's own stack can run out.
        from crank_lang.backends.shared.wasm_binary import Module, call
        module = Module()
        index = module.declare_function((), None, export="uni_run")
        module.define_function(index, (), call(index))
        (self.directory / "module.wasm").write_bytes(module.encode())
        (self.directory / "module.json").write_text(
            '{"__run": {"symbol": "uni_run", "params": [], "return": "i32"}}')
        run = command([*WASM_CALL, self.directory, "__run"])
        self.assertEqual((run.returncode, run.stderr), (1, b"error[R011]: Stack overflow\n"))
        # With places, the host names the innermost function that has one.
        module = Module()
        index = module.declare_function((), None, export="uni_run")
        inner = module.declare_function((), None)
        module.define_function(index, (), call(inner))
        module.define_function(inner, (), call(index))
        module.set_debug_data({index: "spin", inner: "helper"}, places={index: "spin.crk:3:1"})
        (self.directory / "module.wasm").write_bytes(module.encode())
        run = command([*WASM_CALL, self.directory, "__run"])
        self.assertEqual((run.returncode, run.stderr), (1, b"spin.crk:3:1: error[R011]: Stack overflow\n"))

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_engine_trap_without_a_check_names_its_line(self):
        from crank_lang.backends.shared.wasm_binary import Module, OP, call, const
        module = Module()
        index = module.declare_function((), None, export="uni_run")
        inner = module.declare_function((), None)
        step = const(1, "i32") + OP["drop"]
        module.define_function(index, (), step + call(inner), lines=[(0, "top.crk", 2), (len(step), "top.crk", 3)])
        module.set_debug_data({index: "run", inner: "inner"}, {}, {inner: "inner.crk:5:1"})
        module.define_function(inner, (), step + step + OP["unreachable"],
                               lines=[(0, "inner.crk", 7), (len(step), "inner.crk", 8), (2 * len(step), "inner.crk", 9)])
        (self.directory / "module.wasm").write_bytes(module.encode())
        (self.directory / "module.json").write_text(
            '{"__run": {"symbol": "uni_run", "params": [], "return": "i32"}}')
        run = command([*WASM_CALL, self.directory, "__run"])
        self.assertEqual(run.returncode, 1)
        # The engine's own message, at the line of the innermost frame.
        self.assertRegex(run.stderr.decode(), r"^Wasm execution failed: inner\.crk:9: \S")
        # A frame without lines gives way to its caller's.
        module = Module()
        index = module.declare_function((), None, export="uni_run")
        inner = module.declare_function((), None)
        module.define_function(index, (), step + call(inner), lines=[(0, "top.crk", 2), (len(step), "top.crk", 3)])
        module.define_function(inner, (), OP["unreachable"])
        module.set_debug_data({index: "run", inner: "inner"}, {}, {inner: "inner.crk:5:1"})
        (self.directory / "module.wasm").write_bytes(module.encode())
        run = command([*WASM_CALL, self.directory, "__run"])
        self.assertRegex(run.stderr.decode(), r"^Wasm execution failed: top\.crk:3: \S")

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_memory_fault_in_a_direct_debug_program_names_its_line(self):
        # A raw read has no check: only the engine's memory bounds stop it.
        source = self.directory / "fault.crk"
        source.write_text('import "base:ptr"\n\nfn peek(far: i32) -> i32 {\n    mut cell: i32 = 7\n    unsafe {\n'
                          "        let first = ptr.of_mut(mut cell)\n"
                          "        let found = ptr.read(ptr.offset(first, far))\n        return found\n    }\n}\n\n"
                          'fn main() {\n    print("start")\n    print(peek(0))\n    print(peek(500000000))\n}\n')
        output = self.directory / "fault"
        build_direct(checked(source), output, trap_reports=True, line_table=True)
        run = command([*WASM_CALL, output, "__run"])
        self.assertEqual((run.returncode, run.stdout), (1, b"start\n7\n"))
        self.assertRegex(run.stderr.decode(), rf"^Wasm execution failed: {re.escape(str(source))}:7: \S")
        build_direct(checked(source), output, trap_reports=True)
        run = command([*WASM_CALL, output, "__run"])
        self.assertEqual((run.returncode, run.stdout), (1, b"start\n7\n"))
        # peek may have been inlined into main. Either way this is the
        # declaration of the executing function, never the missing statement.
        self.assertRegex(run.stderr.decode(), rf"^Wasm execution failed: {re.escape(str(source))}:(3|12):1: \S")
        build_direct(checked(source), output)
        run = command([*WASM_CALL, output, "__run"])
        self.assertEqual((run.returncode, run.stdout), (1, b"start\n7\n"))
        self.assertNotIn(b"fault.crk", run.stderr)

    def test_line_table_flag_adds_crank_lines(self):
        source = self.directory / "lines.crk"
        source.write_text("fn main() {\n    mut total = 0\n    total = total + 2\n    print(total)\n}\n")
        output = self.directory / "lines"
        build_direct(checked(source), output, trap_reports=True, line_table=True)
        binary = (output / "module.wasm").read_bytes()
        self.assertIn(str(source).encode(), binary[binary.index(b"crank.lines"):binary.rindex(b"\x04name")])
        # The marks that carry a line through the emitter are not in the module.
        self.assertNotIn(b"LKRC", binary)
        with self.assertRaises(ValueError):
            build_direct(checked(source), output, line_table=True)

    def test_lines_are_found_where_a_rewrite_merged_two_statements(self):
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, LINE_MARK
        from crank_lang.backends.shared.wasm_binary import OP, const, local_get, local_set, local_tee
        from crank_lang.backends.direct_wasm.wasm_code import tee_pairs
        backend = object.__new__(DirectWasmBackend)
        backend.line_ids = {("a.crk", 1): 0, ("a.crk", 2): 1, ("a.crk", 3): 2}
        mark = lambda line: const(LINE_MARK | line, "i64") + OP["drop"]
        tail = OP["drop"] + mark(2) + OP["unreachable"]
        # The set and the get of two statements merge across the mark between
        # them, which goes in front of the tee.
        marked = tee_pairs(mark(0) + local_set(0) + mark(1) + local_get(0) + tail)
        self.assertEqual(backend.source_lines(marked),
                         (local_tee(0) + OP["drop"] + OP["unreachable"],
                          [(0, "a.crk", 1), (0, "a.crk", 2), (len(local_tee(0)) + 1, "a.crk", 3)]))
        self.assertEqual(backend.without_line_marks(marked), local_tee(0) + OP["drop"] + OP["unreachable"])

    def test_location_mark_before_any_source_line(self):
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, LINE_MARK, LOCATION_MARK_BIT
        from crank_lang.backends.shared.wasm_binary import OP, const
        backend = object.__new__(DirectWasmBackend)
        backend.line_ids = {}
        backend.location_marks = [("f", "store", 1)]
        backend.location_events = {}
        mark = const(LINE_MARK | LOCATION_MARK_BIT, "i64") + OP["drop"]
        self.assertEqual(backend.source_lines(mark, "f"), (b"", []))
        self.assertEqual(backend.location_events[b"f"], [(0, "f", "store", 1)])

    def test_line_marks_leave_the_code_of_a_debug_module_as_it_was(self):
        # Marks go through the inlining and the rewrites with the code, and
        # each pass that looks at neighbouring instructions looks past them:
        # a debug module has the same code with and without them.
        from unittest import mock
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.backends.shared.wasm_binary import _read_uleb

        def code_section(binary):
            offset = 8
            while offset < len(binary):
                kind = binary[offset]
                size, offset = _read_uleb(binary, offset + 1)
                if kind == 10: return binary[offset:offset + size]
                offset += size

        sources = [*(ROOT / "tests" / "trap").glob("*.crk"), *(ROOT / "benchmarks" / "programs").glob("*/main.crk"),
                   # Direct Wasm refuses core:process (E209) and a library with C (E212).
                   *(p for p in (ROOT / "applications").glob("*/main.crk")
                     if not any(f'import "{name}' in p.read_text() for name in ('core:process"', 'tls:', 'sqlite:')))]
        for source in sorted(sources):
            with self.subTest(source=str(source.relative_to(ROOT))):
                output = self.directory / "marks"
                build_direct(checked(source), output, trap_reports=True, line_table=True)
                marked = code_section((output / "module.wasm").read_bytes())
                with mock.patch.object(DirectWasmBackend, "line_mark", lambda self, n: b""):
                    build_direct(checked(source), output, trap_reports=True, line_table=True)
                self.assertEqual(marked, code_section((output / "module.wasm").read_bytes()))

    def test_direct_debug_modules_name_functions_and_parameters(self):
        source = self.directory / "names.crk"
        source.write_text("fn scale(amount: i32, factor: i32) -> i32 {\n    return amount * factor\n}\n\n"
                          "fn main() {\n    mut total = 0\n    mut index = 0\n    while index < 3 {\n"
                          "        total = total + scale(index, 2)\n        index = index + 1\n    }\n"
                          "    print(total)\n}\n")
        output = self.directory / "names"
        build_direct(checked(source), output, trap_reports=True)
        binary = (output / "module.wasm").read_bytes()
        name = binary[binary.rindex(b"\x04name"):]
        self.assertIn(b"\x04main", name)
        self.assertIn(f"{source}:5:1".encode(), binary[binary.index(b"crank.places"):])
        # The line table is opt-in.
        self.assertNotIn(b"crank.lines", binary)
        if b"scale" in name:  # unless it was inlined away
            self.assertIn(b"\x06amount", name)
            self.assertIn(b"\x06factor", name)
        build_direct(checked(source), output)
        binary = (output / "module.wasm").read_bytes()
        for absent in (b"crank.places", b"crank.lines", b"\x04name", b"names.crk", b"amount"):
            self.assertNotIn(absent, binary)

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_reports_are_taken_once_and_need_no_import(self):
        source = self.directory / "twice.crk"
        source.write_text("export fn trap_report() -> i32 { return 3 }\n"
                          "export extern \"C\" fn at(i: i32) -> i32 {\n    let values = [2]i32 { 7, 8 }\n    return values[i]\n}\n"
                          "export extern \"C\" fn half(n: i32) -> i32 { return 8 / n }\n")
        script = """
import {readFile} from 'node:fs/promises';
const {instantiate} = await import(process.argv[1]);
const bytes = await readFile(process.argv[2]);
const plain = (await WebAssembly.instantiate(bytes, {})).instance.exports;
const {exports} = await instantiate(bytes);
const lines = [];
for (const [name, value] of [['at', 5], ['half', 0]])
  try { exports[name](value); } catch (error) { lines.push(error.message, error instanceof WebAssembly.RuntimeError); }
console.log(JSON.stringify([lines, exports.at(1), exports.trap_report(), plain.at(0)]));
"""
        import json
        for backend, directory in self.wasm_modules(source):
            with self.subTest(backend=backend):
                run = command(["node", "--input-type=module", "-e", script,
                               (ROOT / "runtime/js/wasm-runtime.mjs").as_uri(), directory / "module.wasm"])
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout), [
                    [f"{source}:4:18: error[R004]: Index is outside its bounds", True,
                     f"{source}:6:53: error[R005]: Division by zero", True], 8, 0, 7])

    def test_wasi_modules_write_the_report_to_stderr(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from check_wasi import wasi_command
        source = ROOT / "tests" / "trap" / "zero-division.crk"
        place, code = self.interpreted(source)
        for backend, directory in self.wasm_modules(source, wasi=True):
            with self.subTest(backend=backend):
                run = command(wasi_command(directory / "module.wasm"))
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(f"{place}: error[{code}]: Division by zero\n", run.stderr.decode())

    def test_clang_wasi_debug_modules_write_an_exhausted_stack_to_stderr(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from check_wasi import wasi_command
        source = self.directory / "wide.crk"
        source.write_text(WIDE_ARGUMENTS.replace("b[7] = a[7] + n", "b[7] = n % 5")
                          .replace("+ b[3]", "% 7 + b[3]").replace("deep(a, 20)", "deep(a, 100000000)"))
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                output = self.directory / f"wasi-{optimize}"
                build(checked(source), output, target="wasm", wasi=True, optimize=optimize)
                run = command(wasi_command(output / "module.wasm"))
                self.assertNotEqual(run.returncode, 0)
                # A release build has no check in its functions, and leaves the fault to the host.
                self.assertEqual(run.stderr.count(b"error[R011]: Stack overflow\n"), 0 if optimize else 1, run.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node required for Wasm")
    def test_run_and_test_commands_show_the_report(self):
        source = self.directory / "commands.crk"
        source.write_text('fn main() {\n    assert(1 > 2)\n}\n\ntest "fails" {\n    assert_equal(1, 2)\n}\n')
        for backend in ("wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                crank = [sys.executable, ROOT / "crank"]
                run = command([*crank, "run", "--backend", backend, source])
                self.assertIn(f"{source}:2:11: error[R010]: Assertion failed", run.stderr.decode())
                run = command([*crank, "test", "--backend", backend, source])
                self.assertEqual(run.returncode, 1)
                self.assertIn(f"{source}:6:17: error[R010]: Assertion failed", run.stderr.decode())
                self.assertNotIn(b"unreachable", run.stderr)

    def test_release_and_freestanding_wasm_have_no_report(self):
        source = self.directory / "quiet.crk"
        source.write_text("export extern \"C\" fn half(n: i32) -> i32 { return 8 / n }\n")
        output = self.directory / "quiet"
        for options in ({"profile": "freestanding"}, {"profile": "freestanding", "optimize": True}):
            with self.subTest(backend="clang", **options):
                build(checked(source), output, target="wasm", **options)
                self.assertNotIn(b"trap_report", (output / "module.wasm").read_bytes())
        # A hosted release module reports an exhausted stack and names no source.
        build(checked(source), output, target="wasm", optimize=True)
        binary = (output / "module.wasm").read_bytes()
        self.assertIn(b"trap_report", binary)
        self.assertNotIn(b"quiet.crk", binary)
        for options in ({}, {"profile": "freestanding", "trap_reports": True}):
            with self.subTest(backend="direct", **options):
                build_direct(checked(source), output, **options)
                binary = (output / "module.wasm").read_bytes()
                self.assertNotIn(b"trap_report", binary)
                self.assertNotIn(b"quiet.crk", binary)
                self.assertNotIn(b"crank.places", binary)
                self.assertNotIn(b"crank.lines", binary)
                self.assertNotIn(b"\x04name", binary)

    def test_output_before_the_trap_comes_out(self):
        output = self.program("fn main() {\n    let values = [3]i32 { 1, 2, 3 }\n    print(\"before\")\n"
                              "    mut index = 0\n    while index < 8 {\n"
                              "        print(values[index])\n        index = index + 1\n    }\n}\n")
        run = command([output / host_target().program_name])
        self.assertEqual(run.stdout, b"before\n1\n2\n3\n")
        self.assertEqual(run.stderr.decode(),
                         f"{self.directory / 'main.crk'}:6:21: error[R004]: Index 3 is outside 0..2\n")

    def test_assertion_and_division_codes(self):
        cases = {"R010": "    let one = 1\n    assert(one == 2)", "R005": "    let zero = 0\n    print(4 / zero)"}
        for code, body in cases.items():
            with self.subTest(code=code):
                run = command([self.program("fn main() {\n" + body + "\n}\n") / host_target().program_name])
                self.assertIn("main.crk:3:", run.stderr.decode())
                self.assertIn(f"error[{code}]", run.stderr.decode())

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_stack_overflow_is_r011(self):
        output = self.program(RECURSION.replace("DEPTH", "100000000"))
        run = command([output / host_target().program_name])
        # A debug build names the function that overflowed.
        self.assertEqual((run.stdout, run.stderr),
                         (b"start\n", f"{self.directory / 'main.crk'}:1:1: error[R011]: Stack overflow\n".encode()))
        # The trap instruction raises SIGILL on x86-64 and SIGTRAP on AArch64.
        self.assertIn(-run.returncode, (signal.SIGILL, signal.SIGTRAP))

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_other_faults_keep_their_signal(self):
        output = self.program("import \"base:ptr\"\nfn main() {\n    unsafe {\n"
                              "        let p = ptr.from_address(i32, 4096)\n        print(ptr.read(p))\n    }\n}\n")
        run = command([output / host_target().program_name])
        self.assertEqual((run.returncode, run.stderr), (-signal.SIGSEGV, b""))

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_release_stack_overflow_is_r011_without_a_place(self):
        output = self.program(RECURSION.replace("DEPTH", "100000000"), optimize=True)
        run = command([output / host_target().program_name])
        self.assertEqual((run.stdout, run.stderr), (b"start\n", b"error[R011]: Stack overflow\n"))
        self.assertIn(-run.returncode, (signal.SIGILL, signal.SIGTRAP))
        self.assertNotIn(b"main.crk", (output / host_target().program_name).read_bytes())

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_release_stack_overflow_of_a_huge_frame_is_r011(self):
        # A frame of 512 KiB steps far past the guard page; its first write still lies above the stack pointer.
        names = [f"a{index}" for index in range(8)]
        body = "".join(f"    mut {name} = [8192]u64 {{ repeat 0 }}\n    {name}[n as usize % 8192] = 1\n" for name in names)
        reads = "".join(f"    total += {name}[total as usize % 8192] as i32\n" for name in names)
        text = ("fn down(n: i32) -> i32 {\n    if n == 0 { return 0 }\n" + body + "    mut total: i32 = down(n - 1) + 1\n"
                + reads + "    return total\n}\n\nfn main() {\n    print(\"start\")\n    print(down(100000000))\n}\n")
        output = self.program(text, optimize=True)
        run = command([output / host_target().program_name])
        self.assertEqual((run.stdout, run.stderr), (b"start\n", b"error[R011]: Stack overflow\n"))
        self.assertIn(-run.returncode, (signal.SIGILL, signal.SIGTRAP))

    def foreign(self, text):
        source = self.directory / "foreign.c"
        source.write_text(text)
        subprocess.run(["clang", "-c", "-fPIC", source, "-o", self.directory / "foreign.o"], check=True)
        return [self.directory / "foreign.o"]

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_stack_overflow_with_a_c_import_is_r011(self):
        objects = self.foreign("int foreign_value(int x) { return x; }\n")
        text = ('extern "C" fn foreign_value(x: i32) -> i32;\n' + RECURSION).replace(
            "return down(n - 1) + 1", "unsafe { return down(n - 1) + foreign_value(1) }")
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                run = command([self.program(text.replace("DEPTH", "100000000"), optimize=optimize,
                                            foreign_objects=objects) / host_target().program_name])
                self.assertEqual(run.stdout, b"start\n")
                self.assertTrue(run.stderr.endswith(b"error[R011]: Stack overflow\n"), run.stderr)

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_a_c_library_keeps_its_own_fault_handler(self):
        objects = self.foreign(
            "#include <signal.h>\n#include <unistd.h>\n"
            "static void own(int number) { (void)number; write(2, \"own\\n\", 4); _exit(7); }\n"
            "__attribute__((constructor)) static void install(void) { signal(SIGSEGV, own); }\n"
            "int foreign_value(int x) { return x ? *(volatile int *)4096 : 0; }\n")
        output = self.program('extern "C" fn foreign_value(x: i32) -> i32;\nfn main() {\n'
                              '    unsafe {\n        print(foreign_value(0))\n        print(foreign_value(1))\n    }\n}\n',
                              foreign_objects=objects)
        run = command([output / host_target().program_name])
        # The handler ends the process with _exit, so buffered output is lost.
        self.assertEqual((run.returncode, run.stderr), (7, b"own\n"))

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_worker_stack_overflow_is_r011(self):
        # The caller runs the first task, a long one, so a worker takes the deep one.
        source = self.directory / "main.crk"
        source.write_text(WORKER_RECURSION)
        output = self.directory / "threaded"
        subprocess.run([sys.executable, ROOT / "crank.py", "build", source, "-o", output, "--target", "native", "--threads", "4"],
                       check=True, capture_output=True)
        run = command([output / host_target().program_name])
        self.assertEqual((run.stdout, run.stderr), (b"start\n", f"{source}:4:1: error[R011]: Stack overflow\n".encode()))

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_release_other_faults_keep_their_signal(self):
        output = self.program("import \"base:ptr\"\nfn main() {\n    unsafe {\n"
                              "        let p = ptr.from_address(i32, 4096)\n        print(ptr.read(p))\n    }\n}\n",
                              optimize=True)
        run = command([output / host_target().program_name])
        self.assertEqual((run.returncode, run.stderr), (-signal.SIGSEGV, b""))

    def test_release_text_has_no_report(self):
        output = self.build(ROOT / "tests" / "trap" / "bounds.crk", optimize=True)
        text = "".join(path.read_text() for path in output.rglob("*.[ch]"))
        self.assertNotIn("uni_trap_at", text)
        self.assertNotIn("bounds.crk", text)
        run = command([output / host_target().program_name])
        self.assertIn(run.returncode, TRAP_CODES)
        self.assertEqual(run.stderr, b"")


if __name__ == "__main__":
    unittest.main()
