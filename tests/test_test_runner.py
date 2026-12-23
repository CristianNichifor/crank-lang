"""crank test: filters, expected traps, isolation and the failure summary on every backend."""
import json
import re
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.tooling import run_tests
from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked, command
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.tooling.source_formatter import format_source

TRAPS = ROOT / "tests/fixtures/test-traps.crk"
FAILURES = ROOT / "tests/fixtures/test-failures.crk"
TRY_FAILURES = ROOT / "tests/fixtures/test-try-failures.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
PIC = () if sys.platform == "win32" else ("-fPIC",)
TOOLS = unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")


def crank_test(*args):
    run = command([sys.executable, ROOT / "crank", "test", *args], timeout=120)
    return run.returncode, run.stdout.decode().replace("\r\n", "\n"), run.stderr.decode().replace("\r\n", "\n")


def checked_source(text):
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "main.crk"
        path.write_text(text)
        return checked(path)


class ExpectedTrapSyntaxTests(unittest.TestCase):
    def codes(self, source):
        return [d.code for d in compile_source(source)[3]]

    def test_only_portable_trap_names_are_accepted(self):
        for code in ("R404", "R001", "R099", "R004", "E101", "nothing", "", "4"):
            with self.subTest(code=code):
                self.assertEqual(self.codes(f'test "t" traps {code} {{ assert(true) }}\nfn main() {{}}'), ["E717"])
        self.assertEqual(self.codes('test "t" traps index_out_of_bounds { assert(true) }\nfn main() {}'), [])

    def test_traps_is_not_reserved(self):
        self.assertEqual(self.codes('fn main() { let traps = 1 print(traps) }'), [])

    def test_formatter_keeps_the_clause(self):
        self.assertEqual(format_source('test "t"   traps  index_out_of_bounds{assert(true)}\n'), 'test "t" traps index_out_of_bounds {assert(true)}\n')


class InterpreterRunnerTests(unittest.TestCase):
    def source(self, text):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "runner.crk"
        path.write_text(text)
        return path

    def test_filter_selects_by_substring(self):
        status, out, _ = crank_test("--filter", "sort", self.source(
            'test "sort empty" {}\ntest "merge" { assert(false) }\ntest "stable sort" {}\n'))
        self.assertEqual(status, 0)
        self.assertEqual(out.splitlines(), ["selected 2 of 3 tests matching 'sort'", "PASS sort empty",
                                            "PASS stable sort", "2/2 tests passed"])

    def test_filter_without_a_match_fails(self):
        source = self.source('test "present" {}\n')
        for backend in (*BACKENDS, "all"):
            with self.subTest(backend=backend):
                status, out, err = crank_test("--backend", backend, "--filter", "absent", source)
                self.assertEqual((status, out), (1, ""))
                self.assertIn("--filter 'absent' matches none of the 1 tests in", err)

    def test_compiled_timeout_requires_compiled_tests_and_a_valid_wait(self):
        for value in ("0", "-1", "2147483648", "1.5"):
            with self.subTest(value=value):
                status, out, err = crank_test(TRAPS, "--backend", "all", "--compiled-timeout-ms", value)
                self.assertEqual((status, out), (2, ""))
                self.assertIn("--compiled-timeout-ms", err)
        status, out, err = crank_test(TRAPS, "--compiled-timeout-ms", "1")
        self.assertEqual((status, out), (2, ""))
        self.assertIn("Use --steps for the interpreter", err)

    def test_output_limit_is_per_test(self):
        source = self.source('test "loud" { mut i = 0 while i < 20000 { print("xxxxxxxx") i += 1 } }\n'
                             'test "quiet" { print("heard") }\n')
        status, out, _ = crank_test("--steps", "1000000", source)
        self.assertEqual(status, 1)
        self.assertIn("FAIL loud\nheard\nPASS quiet\n1/2 tests passed\n1 failed:\n", out)

    def test_json_lists_the_failures(self):
        status, out, _ = crank_test("--json", FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(len(json.loads(out)["failed"]), 4)


    def test_try_needs_no_warning(self):
        status, out, err = crank_test(ROOT / "tests/pass/test-try.crk")
        self.assertEqual(status, 0, err)
        self.assertNotIn("warning", out + err)


@TOOLS
class CompiledRunnerTests(unittest.TestCase):
    def test_expected_traps_pass_on_four_backends(self):
        status, out, err = crank_test("--backend", "all", TRAPS)
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out.count("9/9 tests passed"), 4, out)
        self.assertEqual(out.count("before the trap"), 4, out)
        self.assertNotIn("FAIL", out)

    def test_failures_do_not_hide_other_results(self):
        status, out, err = crank_test("--backend", "all", FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("2/6 tests passed"), 4, out)
        self.assertEqual(out.count("output before the failure"), 4, out)
        listed = out[out.index("16 failed:"):]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                label = "" if backend == "interpreter" else f"[{backend}] "
                self.assertIn(f"PASS {label}last passes", out)
                for position, name, reason in (
                        ("9:1", "plain trap", f"{FAILURES}:4:18: error[R004]: Index"),
                        ("11:1", "plain assertion", f"{FAILURES}:13:17: error[R010]: Assertion failed"),
                        ("16:1", "no trap", "expected trap R004, but the test finished without a trap"),
                        ("18:1", "other trap", f"expected trap R004, got {FAILURES}:18:59: error[R010]: Assertion")):
                    self.assertIn(f"  {FAILURES}:{position}: {name} [{backend}]: {reason}", listed)

    def test_a_failed_try_names_its_error_and_line(self):
        status, out, err = crank_test("--backend", "all", TRY_FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("2/10 tests passed"), 4, out)
        self.assertEqual(out.count("heard\n2 0\ncleanup\n"), 4, out)
        self.assertEqual(out.count("0 8\n"), 4, out)
        for leaked in ("never", "\x01", "\x02", "SKIP", "Assertion"):
            self.assertNotIn(leaked, out + err)
        listed = out[out.index("32 failed:"):]
        for backend in BACKENDS:
            for start, name, line, text in (
                    ("24:1", "typed", "29:16", "Fault.Broken"), ("33:1", "try in a loop", "36:22", "Other.NoLuck"),
                    ("41:1", "held result", "44:17", "Other.NoLuck"), ("48:1", "owner", "48:27", "Other.TwoLines"),
                    ("50:1", "builtin", "54:5", "Error.OutOfMemory"), ("57:1", "slab", "62:18", "SlabError.SlabFull"),
                    ("66:1", "checked arithmetic", "68:15", "Error.Overflow")):
                with self.subTest(backend=backend, test=name):
                    self.assertIn(f"  {TRY_FAILURES}:{start}: {name} [{backend}]: {TRY_FAILURES}:{line}: error: {text}\n", listed)
            self.assertIn(f"an error is not the trap [{backend}]: expected trap R010, got {TRY_FAILURES}:73:11: error: Fault.Late\n", listed)

    def test_try_changes_only_the_test_that_uses_it(self):
        plain = ('error Error { Failed }\n\nfn value() -> Error!i32 { return 1 }\nfn main() { print(value() catch 2) }\n'
                 'test "plain" { assert_equal(value() catch 2, 1) }\n')
        program = checked_source(plain)
        self.assertEqual([t.value for t in program.tests], ["__test_0"])
        self.assertEqual(program.tests[0].attrs["return"].name, "void")
        self.assertFalse([name for name in program.functions if "failed" in name or "body" in name])
        both = checked_source(plain + 'test "try" { assert_equal(try value(), 1) }\n')
        self.assertEqual(sorted(set(both.functions) - set(program.functions)), 
                         ["__error_name_Error", "__test_1", "__test_1_body", "__test_failed_Error"])
        shown = [re.sub(r"'[^']*main.crk'", "", str(p.functions["__test_0"].dump())) for p in (program, both)]
        self.assertEqual(*shown)

    def test_filter_on_compiled_backends(self):
        for backend in BACKENDS[1:]:
            with self.subTest(backend=backend):
                status, out, err = crank_test("--backend", backend, "--filter", "overflow", TRAPS)
                self.assertEqual(status, 0, err)
                self.assertEqual(out.splitlines(), [
                    "selected 2 of 9 tests matching 'overflow'", f"PASS [{backend}] overflow",
                    f"PASS [{backend}] stack overflow", f"[{backend}] 2/2 tests passed"])

    def outcomes(self, text, timeout):
        """{backend: outcomes} of the tests in text."""
        results = {}
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text(text)
            for backend in BACKENDS[1:]:
                ir, folder = checked(source), Path(temporary) / backend
                if backend == "direct-wasm": _, manifest = build_direct(ir, folder, trap_reports=True)
                else: _, manifest = build(ir, folder, target=backend)
                found = run_tests.cases(ir.tests, source)
                results[backend] = [(case.name, outcome) for case, outcome in
                                    run_tests.RUNNERS[backend](folder, manifest, found, timeout)]
        return results

    def test_a_hanging_test_costs_only_itself(self):
        results = self.outcomes('test "before" { print("a") }\n'
                                'test "hangs" { mut i = 0 while i < 2 { i = 1 } }\n'
                                'test "after" { print("b") }\n', timeout=2)
        for backend, found in results.items():
            with self.subTest(backend=backend):
                self.assertEqual([(name, outcome.ended, outcome.output) for name, outcome in found],
                                 [("before", None, "a\n"),
                                  ("hangs", "timed out waiting for a test result (--compiled-timeout-ms 2000)", ""),
                                  ("after", None, "b\n")])

    def test_cli_budgets_are_independent_and_reset_after_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "budget.crk"
            source.write_text('test "spin" traps assertion_failed { mut i = 0 while i < 2 { i = 1 } }\n'
                              'test "next" { assert(true) }\n')
            status, out, err = crank_test(source, "--backend", "all", "--json", "--steps", "64",
                                          "--compiled-timeout-ms", "1234")
        self.assertEqual(status, 1, out + err)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["failed"]), 4, report)
        self.assertIn("error[R001]: Execution budget exceeded (64 steps)", report["failed"][0])
        self.assertIn("PASS next", report["output"])
        for backend, failure in zip(BACKENDS[1:], report["failed"][1:]):
            self.assertIn(f"spin [{backend}]: expected trap R010, got timed out", failure)
            self.assertIn("--compiled-timeout-ms 1234", failure)
            self.assertIn(f"PASS [{backend}] next", report["output"])

    def test_output_this_process_buffered_is_not_a_test_output(self):
        import ctypes
        import os
        libc = ctypes.CDLL("ucrtbase" if sys.platform == "win32" else None)
        saved = os.dup(1)
        try:
            with open(os.devnull, "w") as null: os.dup2(null.fileno(), 1)
            sys.stdout.write("pending")
            if sys.platform == "win32": libc.puts(b"pending")
            else: libc.printf(b"pending")
            results = self.outcomes('test "quiet" { }\ntest "loud" { print("a") }\n', timeout=15)
        finally:
            sys.stdout.flush()
            libc.fflush(None)
            os.dup2(saved, 1)
            os.close(saved)
        found = results["native"]
        self.assertEqual([(name, outcome.ended, outcome.output) for name, outcome in found],
                         [("quiet", None, ""), ("loud", None, "a\n")])

    def test_direct_wasm_gap_is_a_visible_skip(self):
        import contextlib
        import io
        import crank
        from crank_lang.frontend.frontend import Token
        refusal = Fault("W001", "Direct Wasm: unsupported", Token("id", "x", 0, 1, 1, 1))
        out = io.StringIO()
        with patch("crank_lang.backends.direct_wasm.direct_wasm.build", side_effect=refusal), contextlib.redirect_stdout(out), \
                patch.object(sys, "argv", ["crank", "test", "--backend", "all", str(TRAPS)]):
            self.assertEqual(crank.main(), 0)
        self.assertIn("SKIP [direct-wasm] ", out.getvalue())
        self.assertIn("Direct Wasm: unsupported", out.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "Only Linux pipes cores to a collector")
    def test_children_that_trap_never_feed_a_core_collector(self):
        # core(5): a piped core ignores a limit of 0, but not a limit of 1.
        script = ("import resource; from crank_lang.tooling.child_process import no_core_dump\n"
                  "hard = resource.getrlimit(resource.RLIMIT_CORE)[1]; no_core_dump()\n"
                  "print(resource.getrlimit(resource.RLIMIT_CORE) == (1 if hard else 0, hard))")
        run = command([sys.executable, "-c", script], cwd=ROOT)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, b"True"), run.stderr)

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "Native test stack watch required")
    def test_native_bad_pointer_does_not_pass_as_stack_overflow(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text('import "base:ptr"\n'
                              'test "bad pointer" traps stack_overflow {\n'
                              '    unsafe {\n'
                              '        let p = ptr.from_address(i32, 4096)\n'
                              '        print(ptr.read(p))\n'
                              '    }\n'
                              '}\n')
            status, out, err = crank_test("--backend", "native", source)
            self.assertEqual(status, 1, out + err)
            if sys.platform == "win32":
                self.assertIn("expected trap R011, got native exception without a trap report", out)
            else:
                self.assertRegex(out, r"expected trap R011, got killed by SIG(SEGV|BUS) without a trap report")

    def test_debug_and_release_builds_have_the_test_hook(self):
        # Both name a stack overflow; only a static build has no watch.
        with tempfile.TemporaryDirectory() as temporary:
            for optimize in (False, True):
                folder = Path(temporary) / str(optimize)
                build(checked(TRAPS), folder, target="native", optimize=optimize)
                self.assertIn("crank_watch_stack", (folder / "module.c").read_text())


LOST = '''import "base:mem"

error Error { include mem.Error, Refused = "refused" }

type Lost { data: Buffer(u8) }
type Kept { data: Buffer(u8) }
fn lost() -> Error!Lost { mut heap = system_allocator() return Lost { data: try buffer(u8, mut heap, 40) } }
fn refused() -> Error!void { fail Error.Refused }
test "kept" { mut heap = system_allocator() let a = Kept { data: try buffer(u8, mut heap, 8) } }
test "lost" { let a = try lost() print("heard") }
test "lost in a container" {
    mut heap = system_allocator()
    mut rows = try buffer.reserve(Lost, mut heap, 2)
    try buffer.push(mut rows, try lost())
    try buffer.push(mut rows, try lost())
}
test "lost in an arena" {
    mut system_heap = system_allocator()
    mut space = try arena(mut system_heap, 256)
    let carve = try buffer.reserve(u8, mut space, 8)
    let a = try lost()
    assert_equal(carve.len, 0)
}
test "lost before an error" { let a = try lost() try refused() }
test "lost before a trap" traps assertion_failed { let a = try lost() assert(a.data.len == 0) }
test "kept again" { mut heap = system_allocator() let a = Kept { data: try buffer(u8, mut heap, 8) } }
fn main() {}
'''


@TOOLS
class LeakTests(unittest.TestCase):
    LEAKS = ROOT / "tests/fixtures/test-leaks.crk"

    def test_a_lost_owner_fails_only_its_own_test(self):
        status, out, err = crank_test("--backend", "all", self.LEAKS)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("3/7 tests passed"), 4, out)
        listed = out[out.index("16 failed:"):]
        for backend in BACKENDS:
            stops = backend == "interpreter"
            raw = f"{self.LEAKS}:20:22: error[R035]: Raw access conflicts with a live loan"
            for position, name, reason in (
                    ("33:1", "one", raw if stops else "leaked 1 allocation"),
                    ("35:1", "two", raw if stops else "leaked 2 allocations"),
                    ("41:1", "error first", raw if stops else f"{self.LEAKS}:43:5: error: Error.Refused"),
                    ("52:1", "trap missing", f"expected trap R010, got {raw}" if stops else
                     "expected trap R010, but the test finished without a trap")):
                with self.subTest(backend=backend, test=name):
                    self.assertIn(f"  {self.LEAKS}:{position}: {name} [{backend}]: {reason}\n", listed + "\n")

    def faulty(self, patches, *args):
        """crank test of LOST in this process, with the given faults in the compiler."""
        import contextlib
        import io
        import crank
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as faults:
            source = Path(temporary) / "faulty.crk"
            source.write_text(LOST)
            for fault in patches: faults.enter_context(fault)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(sys, "argv", ["crank", "test", "--backend", "all", *args, str(source)]):
                status = crank.main()
        return status, out.getvalue()

    def forgetful(self, *args):
        """A compiler that forgets to destroy Lost."""
        from crank_lang.backends.shared import backend_cleanup
        from crank_lang.interpreter import runtime
        plan, release = backend_cleanup.DestructionPlans._plan, runtime.Interpreter.release

        def without_lost(plans, ty):
            return backend_cleanup.DestructionPlan(ty, True) if ty.name == "Lost" else plan(plans, ty)

        def keep_lost(vm, value, ty=None):
            if not (isinstance(value, runtime.Buffer) and len(value.data) == 40): release(vm, value, ty)

        return self.faulty([patch.object(backend_cleanup.DestructionPlans, "_plan", without_lost),
                            patch.object(runtime.Interpreter, "release", keep_lost)], *args)

    def eager(self, count_only):
        """A compiler that releases Lost twice, or only counts its release twice."""
        from crank_lang.backends.c import backend
        from crank_lang.backends.direct_wasm import direct_wasm_memory
        from crank_lang.interpreter import runtime
        from crank_lang.frontend.frontend import Ty
        from crank_lang.backends.direct_wasm.wasm_binary import OP, call, const, global_get, global_set
        release = runtime.Interpreter.release
        emit, destroy = backend.CBackend.emit_destruction, direct_wasm_memory.MemoryEmitter.destroy

        def release_twice(vm, value, ty=None):
            # Buffer.released makes a second release do nothing, so only the count can fall here.
            vm.live -= isinstance(value, runtime.Buffer) and not value.released and len(value.data) == 40
            release(vm, value, ty)

        def emit_twice(emitter, value, plan):
            if plan.ty.name == "Lost":
                data = f"({value}).f_data.data"
                emitter.line(f"if ({data}) --uni_live_allocations;" if count_only else f"uni_release({data});")
            emit(emitter, value, plan)

        def destroy_twice(emitter, address, ty, *args, **kwargs):
            code = b""
            if ty.name == "Lost":
                allocator = emitter.backend.allocator
                field = direct_wasm_memory.add_offset(address, emitter.layout(ty).offset("f_data"))
                data = emitter.data(field, Ty("buffer", Ty("u8")))
                code = (global_get(allocator.live) + data + const(0, "i32") + OP["i32.ne"] + OP["i64.extend_i32_u"]
                        + OP["i64.sub"] + global_set(allocator.live)) if count_only else data + call(allocator.release)
            return code + destroy(emitter, address, ty, *args, **kwargs)

        return self.faulty([patch.object(runtime.Interpreter, "release", release_twice),
                            patch.object(backend.CBackend, "emit_destruction", emit_twice),
                            patch.object(direct_wasm_memory.MemoryEmitter, "destroy", destroy_twice)])

    def test_four_backends_give_one_verdict(self):
        for limited in (False, True):
            status, out = self.forgetful(*(("--memory-limit", "65536") if limited else ()))
            self.assertEqual(status, 1)
            self.assertEqual(out.count("3/7 tests passed"), 4, out)
            for backend in BACKENDS:
                # A compiled backend counts bytes only under --memory-limit.
                sized = limited or backend == "interpreter"
                for name, reason in (("lost", "leaked 1 allocation" + " (48 bytes)" * sized),
                                     ("lost in a container", "leaked 2 allocations" + " (96 bytes)" * sized),
                                     ("lost in an arena", "leaked 1 allocation" + " (48 bytes)" * sized)):
                    with self.subTest(backend=backend, test=name, limited=limited):
                        self.assertIn(f": {name} [{backend}]: {reason}\n", out)
                self.assertRegex(out, rf"lost before an error \[{backend}\]: .*: error: Error.Refused\n")

    def test_a_count_below_the_start_fails(self):
        status, out = self.eager(count_only=True)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("3/7 tests passed"), 4, out)
        for backend in BACKENDS:
            for name, count in (("lost", "1 allocation"), ("lost in a container", "2 allocations"),
                                ("lost in an arena", "1 allocation")):
                with self.subTest(backend=backend, test=name):
                    self.assertIn(f": {name} [{backend}]: released {count} more than it made\n", out)

    def test_a_second_release_fails_the_test_on_compiled_backends(self):
        status, out = self.eager(count_only=False)
        self.assertEqual(status, 1)
        for backend in BACKENDS[1:]:
            for name in ("lost", "lost in a container", "lost in an arena"):
                with self.subTest(backend=backend, test=name):
                    self.assertIn(f"FAIL [{backend}] {name}\n", out)
            for name in ("kept", "kept again"): self.assertIn(f"PASS [{backend}] {name}\n", out)

    def test_only_a_test_build_has_the_readers(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text(LOST)
            for backend in ("native", "wasm", "direct-wasm"):
                for tests in (True, False):
                    with self.subTest(backend=backend, tests=tests):
                        checker = compile_source(LOST)[2]
                        checker.include_tests = tests
                        folder = Path(temporary) / f"{backend}-{tests}"
                        if backend == "direct-wasm": build_direct(checker, folder)
                        else: build(checker, folder, target=backend)
                        artifact = (folder / ("module.c" if backend == "native" else "module.wasm")).read_bytes()
                        self.assertEqual(b"crank_live_allocations" in artifact, tests)
                        self.assertNotIn(b"crank_live_bytes", artifact)

    def test_storage_that_c_allocates_is_not_counted(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "keep.c").write_text("#include <stdint.h>\n#include <stdlib.h>\nstatic void *kept;\n"
                                           "int32_t keep_bytes(int32_t n) { kept = malloc((size_t)n); return kept != 0; }\n")
            made = command(["clang", *PIC, "-c", folder / "keep.c", "-o", folder / "keep.o"])
            self.assertEqual(made.returncode, 0, made.stderr)
            source = folder / "main.crk"
            source.write_text('extern "C" fn keep_bytes(n: i32) -> i32;\ntype Lost { data: Buffer(u8) }\n'
                              'test "c keeps" { mut heap = system_allocator() let data = try buffer(u8, mut heap, 4) unsafe { assert_equal(keep_bytes(64), 1) } }\n'
                              'fn main() {}\n')
            ir = checked(source)
            _, manifest = build(ir, folder / "out", target="native", foreign_objects=[folder / "keep.o"])
            found = run_tests.cases(ir.tests, source)
            (_, outcome), = run_tests.run_native(folder / "out", manifest, found)
            self.assertEqual((outcome.ended, outcome.leaked), (None, 0), outcome)

    def test_native_tests_link_c(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "triple.c").write_text("int triple(int value) { return value * 3; }\n")
            made = command(["clang", *PIC, "-c", folder / "triple.c", "-o", folder / "triple.o"])
            self.assertEqual(made.returncode, 0, made.stderr)
            source = folder / "main.crk"
            source.write_text('extern "C" fn triple(value: i32) -> i32;\nextern "C" fn abs(value: i32) -> i32;\n'
                              'test "object" { unsafe { assert(triple(3) == 9) } }\n'
                              'test "library" { unsafe { assert(abs(-3) == 3) } }\nfn main() {}\n')
            # The MSVC target supplies abs through its default CRT.
            links = ("--foreign-object", folder / "triple.o")
            if sys.platform != "win32": links += ("--link-library", "c")
            status, out, errors = crank_test(source, "--backend", "native", *links)
            self.assertEqual((status, out), (0, "PASS [native] object\nPASS [native] library\n[native] 2/2 tests passed\n"), errors)
            for backend in ("interpreter", "wasm", "direct-wasm", "all"):
                status, out, errors = crank_test(source, "--backend", backend, *links)
                self.assertEqual((status, out), (1, ""), backend)
                self.assertIn("require --backend native", errors)


class NativeOutcomeTests(unittest.TestCase):
    def test_only_a_signal_after_a_report_is_a_trap(self):
        report = "main.crk:1:2: error[R004]: Index\n"
        trap = run_tests._native_outcome(-4, 15, "", "note\n" + report)
        self.assertEqual((trap.code, trap.ended, trap.errors), ("R004", report.rstrip(), "note\n"))
        self.assertIsNone(run_tests._native_outcome(1, 15, "", report).code)
        crash = run_tests._native_outcome(-11, 15, "", "")
        self.assertEqual((crash.code, crash.ended), (None, "killed by SIGSEGV without a trap report"))


if __name__ == "__main__":
    unittest.main()
