"""Slice C1 of docs/design/concurrency-design.md on the four backends."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIXTURE = ROOT / "tests" / "pass" / "task-scope.crk"
SELECTED = ROOT / "tests" / "exit" / "task-scope-selected-error.crk"
CANCEL = ROOT / "tests" / "pass" / "task-cancel.crk"
REQUEST = ROOT / "tests" / "pass" / "task-request-cancel.crk"
SHADOW = ROOT / "tests" / "pass" / "task-cancel-shadow.crk"
DEADLINE = ROOT / "tests" / "pass" / "task-deadline.crk"
LIVE_DEADLINE = ROOT / "tests" / "pass" / "task-deadline-live.crk"
ARGUMENTS = ROOT / "tests" / "pass" / "task-spawn-arguments.crk"
PARALLEL = ROOT / "tests" / "pass" / "task-parallel.crk"
ALLOCATING = ROOT / "tests" / "pass" / "task-parallel-alloc.crk"
VIEWS = ROOT / "tests" / "pass" / "task-view-batch.crk"
LOWERED = ROOT / "tests" / "pass" / "task-wait-lowered.crk"
SHARED = ROOT / "tests" / "pass" / "task-shared-arena.crk"
QUALIFIED = ROOT / "tests" / "pass" / "task-parallel-qualified.crk"
HIDDEN = ROOT / "tests" / "pass" / "task-hidden-calls.crk"
DROP_OUTPUT = ROOT / "tests" / "pass" / "task-drop-output.crk"
SPAWN_ERRORS = {"spawn-argument-type.crk": ("E103", ":13:40:"), "spawn-argument-count.crk": ("E108", ":13:39:")}
REJECTS = sorted((ROOT / "tests" / "reject").glob("task-*.crk"))
PLAIN = ROOT / "examples" / "errors.crk"


def run(*command, check=True):
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=120, cwd=ROOT)
    if check and done.returncode:
        raise AssertionError(f"{command}: {done.stdout}{done.stderr}")
    return done


def uni(*arguments, check=True):
    return run(sys.executable, ROOT / "crank", *arguments, check=check)


def build(source, folder, *options):
    uni("build", "-o", folder, *options, source)
    return Path(folder)


class TaskScopeTest(unittest.TestCase):
    def test_four_backends_agree(self):
        self.agree(FIXTURE, ["lends 411", "caught -3"])

    def test_cancellation_agrees_on_four_backends(self):
        self.agree(CANCEL, ["21", "103", "-1", "18"])

    def test_request_cancel_agrees_on_four_backends(self):
        self.agree(REQUEST, ["21", "-1", "7", "-2", "-3"])

    def test_deadline_agrees_on_four_backends(self):
        self.agree(DEADLINE, ["0", "-1", "-5", "13", "true", "-1", "13"])

    def test_running_task_notices_deadline_on_four_backends(self):
        self.agree(LIVE_DEADLINE, ["-3", "-3", "7"])

    def test_deadline_failure_reads_deadline_exceeded(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "deadline.crk"
            source.write_text(DEADLINE.read_text().replace("print(expired_now(test) catch -1)", "print(try expired_now(test))"))
            done = uni("run", source, check=False)
            self.assertEqual(done.returncode, 1)
            self.assertIn("deadline exceeded", done.stdout + done.stderr)

    def test_shadowed_token_name_agrees_on_four_backends(self):
        self.agree(SHADOW, ["55", "-1"])

    def test_owned_view_ref_and_mut_arguments_agree(self):
        self.agree(ARGUMENTS, ["arguments 1071", "arguments -1"])

    def test_threaded_native_matches_the_sequential_executor(self):
        self.agree(PARALLEL, ["fan 4359862068", "failing -1", "many 80630561998"])
        interpreter = [line for line in uni("run", PARALLEL).stdout.splitlines() if "interpreter steps" not in line]
        with tempfile.TemporaryDirectory() as folder:
            for threads in ("1", "4"):
                native = build(PARALLEL, Path(folder) / threads, "--target", "native", "--threads", threads)
                self.assertIn("uni_task_group(u_task_group", "".join(p.read_text() for p in (native / ".native-cache").glob("*.c")))
                self.assertEqual(run(native / "program").stdout.splitlines(), interpreter, threads)
                symbols = subprocess.run(["nm", native / "program"], capture_output=True, text=True, check=True).stdout
                pools = [line.split()[1] for line in symbols.splitlines() if line.endswith(" uni_pool")]
                self.assertEqual(pools, ["V"], "one weak pool per program")
            for fixture in (FIXTURE, SELECTED, ARGUMENTS):
                plain = build(fixture, Path(folder) / "plain", "--target", "native")
                threaded = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
                expected = run(plain / "program", check=False)
                done = run(threaded / "program", check=False)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (expected.returncode, expected.stdout, expected.stderr), fixture.name)

    def test_small_callee_runs_inline_and_a_loop_goes_to_the_pool(self):
        source = """error Error { include task.Error }
fn sq(x: i64) -> i64 {
    return x * x + 1
}

fn spin(x: i64) -> i64 {
    mut acc: i64 = 0
    mut i: i64 = 0
    while i < x {
        acc += i
        i += 1
    }
    return acc
}

fn fan(base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, sq(base)
        let b = try spawn tasks, sq(base + 1)
        let c = try spawn tasks, spin(base)
        let d = try spawn tasks, spin(base + 1)
        total = try task.join(move a) + try task.join(move b) + try task.join(move c) + try task.join(move d)
    }
    return total
}

fn main() {
    print("fan", fan(40) catch -1)
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "small.crk"
            fixture.write_text(source)
            self.agree(fixture, ["fan 4883"])
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertIn("uni_task_group(u_task_group", text)
            self.assertEqual(text.count("typedef struct { uni_task task;"), 2, "only the loop callee gets a task frame")
            self.assertEqual(run(native / "program").stdout, "fan 4883\n")

    def test_allocating_and_closure_spawns_run_on_the_pool(self):
        expected = ["owned 308", "moved 4494", "closures 567590"]
        self.agree(ALLOCATING, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(ALLOCATING, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 3, "owned results, moved arguments and closures")
            self.assertEqual(run(native / "program").stdout.splitlines(), expected)

    def test_a_reader_of_a_lent_buffer_can_spawn(self):
        self.assertEqual(self.batches(ROOT / "tests" / "pass" / "task-readonly-buffer.crk"), [2])

    def batches(self, fixture, *flags):
        """The pooled batch sizes of the threaded build, after it and every backend agreed on the output."""
        expected = [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line]
        self.agree(fixture, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4", *flags)
            self.assertEqual(run(native / "program").stdout.splitlines(), expected)
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            return sorted(int(size) for size in re.findall(r"uni_task_group\(u_task_group\w*, (\d+)\)", text))

    def test_a_spawn_that_changes_viewed_storage_ends_the_batch(self):
        # through_values(0) and together share no storage between their pooled spawns.
        self.assertEqual(self.batches(VIEWS), [1] * 8 + [2, 3, 4])

    def test_a_statement_lowering_replaces_waits_for_the_batch(self):
        self.assertEqual(self.batches(LOWERED), [2] * 5)

    def test_a_spawn_that_shares_an_arena_ends_the_batch(self):
        # own_arenas keeps its five spawns together: two arenas of their own and the system heap.
        self.assertEqual(self.batches(SHARED), [1] * 8 + [5])
        self.batches(SHARED, "--memory-limit", "1MiB")

    def test_observable_effects_and_mut_captures_stay_on_the_caller(self):
        source = """error Error { include task.Error }
fn noisy(x: i64) -> i64 {
    mut i: i64 = 0
    while i < x { i += 1 }
    print("noisy", x)
    return i
}

fn fold(count: i64, step: ref fn(i64) -> i64) -> Error!i64 {
    mut acc: i64 = 0
    mut i: i64 = 0
    while i < count {
        acc += step(i)
        i += 1
    }
    return acc
}

fn fan(base: i64) -> Error!i64 {
    mut total: i64 = 0
    mut seen: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, noisy(base)
        let b = try spawn tasks, noisy(base + 1)
        let c = try spawn tasks, fold(base, fn [mut seen](x: i64) -> i64 {
            seen += 1
            return x
        })
        total = try task.join(move a) + try task.join(move b) + try task.join(move c)
    }
    return total + seen
}

fn main() {
    print("fan", fan(5) catch -1)
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "effects.crk"
            fixture.write_text(source)
            expected = ["noisy 5", "noisy 6", "fan 26"]
            self.agree(fixture, expected)
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertNotIn("uni_task_group(u_task_group", text)
            self.assertEqual(run(native / "program").stdout.splitlines(), expected)

    def test_a_task_whose_drop_prints_stays_on_the_caller(self):
        expected = uni("run", DROP_OUTPUT).stdout.splitlines()
        self.assertEqual([line for line in expected if line.startswith("drop")], [f"drop {i}" for i in range(1, 10)])
        self.agree(DROP_OUTPUT, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(DROP_OUTPUT, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            for _ in range(5): self.assertEqual(run(native / "program").stdout.splitlines(), expected)
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            # The two quiet tasks of mixed() are the only batch left.
            self.assertEqual(set(re.findall(r"uni_task_group\(u_task_group\w*, (\d+)\)", text)), {"2"})

    def test_a_move_after_a_pooled_view_ends_the_batch(self):
        source = """import "base:mem"
error Error { include mem.Error }
fn first(data: []u8) -> Error!i64 {
    mut sum: i64 = 0
    for byte in data { sum += byte as i64 }
    return sum
}

fn total(data: Buffer(u8)) -> Error!i64 {
    mut sum: i64 = 0
    for byte in data[0..data.len] { sum += byte as i64 }
    return sum
}

fn run() -> Error!i64 {
    mut heap = system_allocator()
    let bytes = try buffer_fill(mut heap, 64, 3 as u8)
    mut sum: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, first(bytes[0..bytes.len])
        let b = try spawn tasks, total(move bytes)
        sum = try task.join(move a) + try task.join(move b)
    }
    return sum
}

fn main() {
    print("hazard", run() catch -1)
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "hazard.crk"
            fixture.write_text(source)
            self.agree(fixture, ["hazard 384"])
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 2, "the view and the move run in separate batches")
            self.assertEqual(run(native / "program").stdout, "hazard 384\n")

    def test_a_loop_in_a_closure_argument_sends_the_spawn_to_the_pool(self):
        source = """error Error { include task.Error }
fn apply(x: i64, f: ref fn(i64) -> i64) -> Error!i64 {
    return f(x)
}

fn fan(base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, apply(base, fn [](x: i64) -> i64 {
            mut acc: i64 = 0
            mut i: i64 = 0
            while i < x {
                acc += i
                i += 1
            }
            return acc
        })
        let b = try spawn tasks, apply(base + 1, fn [](x: i64) -> i64 { return x * 2 })
        total = try task.join(move a) + try task.join(move b)
    }
    return total
}

fn main() {
    print("fan", fan(40) catch -1)
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "closure-cost.crk"
            fixture.write_text(source)
            self.agree(fixture, ["fan 862"])
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertIn("uni_task_group(u_task_group", text)
            self.assertEqual(text.count("typedef struct { uni_task task;"), 1, "only the looping closure gets a task frame")
            self.assertEqual(run(native / "program").stdout, "fan 862\n")

    def test_threaded_allocation_is_free_of_data_races(self):
        """ThreadSanitizer over the allocating fixture: the runtime counters a pool task updates
        are atomic. Skipped where Clang has no TSan runtime."""
        with tempfile.TemporaryDirectory() as folder:
            done = self.sanitized(build(ALLOCATING, Path(folder) / "threaded", "--target", "native", "--threads", "4"))
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.stdout.splitlines(), ["owned 308", "moved 4494", "closures 567590"])

    def sanitized(self, native):
        cache, program = native / ".native-cache", native / "tsan"
        compiled = subprocess.run(["clang", "-O1", "-g", "-fsanitize=thread", "-pthread", "-DUNI_THREADS=4", "-I", str(cache),
                                   *map(str, sorted(cache.glob("*.c"))), "-o", str(program), "-lm"],
                                  capture_output=True, text=True, timeout=120)
        if compiled.returncode:
            self.skipTest(f"no ThreadSanitizer: {compiled.stderr[:200]}")
        return subprocess.run([str(program)], capture_output=True, text=True, timeout=120, env={"TSAN_OPTIONS": "halt_on_error=1"})

    def test_effects_behind_calls_that_the_source_hides_stay_on_the_caller(self):
        """A trait method with the name of a function or a builtin, the methods of an iteration, a
        bounded generic, a closure and a Drop open an arena: only the batch without one is pooled."""
        expected = ["300 600 300 600", "1200 1500 300 600", "300 600 300 600", "300 600"]
        self.agree(HIDDEN, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(HIDDEN, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(re.findall(r"uni_task_group\(u_task_group_\d+, (\d+)", text), ["2"])
            done = self.sanitized(native)
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.stdout.splitlines(), expected)

    def test_two_tasks_never_share_an_arena_slot(self):
        """The second line of defence: with the decision switched off, the same tasks open arenas
        on the pool, and the table still gives each arena a slot of its own."""
        with tempfile.TemporaryDirectory() as folder:
            switched_off = ("import sys, crank; from crank_lang.semantics import drop_calls; "
                            "drop_calls.pool_safe = lambda *_: True; crank.main()")
            run(sys.executable, "-c", switched_off, "build", "-o", folder, "--target", "native", "--threads", "4", HIDDEN)
            text = "".join(p.read_text() for p in (Path(folder) / ".native-cache").glob("*.c"))
            self.assertIn("uni_task_group(u_task_group", text)
            done = self.sanitized(Path(folder))
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.returncode, 0)

    def test_qualified_calls_in_spawned_tasks(self):
        """x.name(...) checks like name(x, ...): safe builtins and task-safe user functions pool,
        a qualified call to an effect stays on the caller, a loop behind one counts in the cutoff."""
        expected = ["qualified 2215894185378308076", "shout 5", "shout 6", "effects 11", "reached 1000000"]
        self.agree(QUALIFIED, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(QUALIFIED, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 2, "the builtin fan-out and the reached loop, not the effect")
            self.assertEqual(text.count("typedef struct { uni_task task;"), 5, "three builtin spawns and two reached loops")
            self.assertEqual(run(native / "program").stdout.splitlines(), expected)

    def test_submit_cost_falls_with_the_batch(self):
        from crank_lang.frontend import task_forms
        costs = [task_forms.submit_cost(n) for n in (1, 2, 3, 4, 7, 8, 64)]
        self.assertEqual(costs, sorted(costs, reverse=True), "never higher for a larger batch")
        self.assertEqual(task_forms.submit_cost(2), task_forms.TASK_SUBMIT_COST)
        self.assertEqual(task_forms.submit_cost(3), task_forms.submit_cost(2), "between probes, the smaller batch's cost")
        self.assertLess(task_forms.submit_cost(8), task_forms.submit_cost(4))

    def test_a_wide_batch_pools_mid_sized_callees(self):
        """A loop-free callee between the 4-batch and the 2-batch cutoff stays inline in a pair and
        goes to the pool in a run of four spawns."""
        terms = " + ".join(f"x / {k}" for k in range(3, 63))
        def fan(width):
            spawns = "\n".join(f"        let t{i} = try spawn tasks, mid(base + {i})" for i in range(width))
            joins = " + ".join(f"try task.join(move t{i})" for i in range(width))
            return f"""fn fan{width}(base: i64) -> Error!i64 {{
    mut total: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {{
{spawns}
        total = {joins}
    }}
    return total
}}
"""
        source = f"error Error {{ include task.Error }}\n\nfn mid(x: i64) -> i64 {{\n    return {terms}\n}}\n\n{fan(2)}\n{fan(4)}\nfn main() {{\n    print(\"pair\", fan2(1000) catch -1)\n    print(\"wide\", fan4(1000) catch -1)\n}}\n"
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "batch.crk"
            fixture.write_text(source)
            plain = build(fixture, Path(folder) / "plain", "--target", "native")
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 1, "only the run of four is pooled")
            self.assertEqual(run(native / "program").stdout, run(plain / "program").stdout)

    def test_static_cost_weighs_division_and_allocation(self):
        from crank_lang.frontend import task_forms
        from crank_lang.frontend.frontend import Node
        token = None
        division = Node("binary", token, "/", [])
        addition = Node("binary", token, "+", [])
        allocation = Node("call", token, None, [Node("name", token, "buffer")])
        self.assertGreater(task_forms._node_cost(division), task_forms._node_cost(addition))
        self.assertEqual(task_forms._node_cost(allocation), task_forms._ALLOCATING_CALL_COST)

    def test_spawn_in_an_imported_module(self):
        library = """pub error Error { include task.Error }
fn sq(x: i64) -> i64 {
    return x * x
}

export fn fan(base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, sq(base + 1)
        let b = try spawn tasks, sq(base + 2)
        total = try task.join(move a) + try task.join(move b)
    }
    return total
}
"""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "fanlib.crk").write_text(library)
            fixture = Path(folder) / "main.crk"
            fixture.write_text('import fanlib.{fan}\n\nfn main() {\n    print("fan", fan(3) catch -1)\n}\n')
            self.agree(fixture, ["fan 41"])
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            self.assertEqual(run(native / "program").stdout, "fan 41\n")

    def test_spawn_argument_errors_point_at_the_spawn(self):
        for name, (code, place) in SPAWN_ERRORS.items():
            done = uni("check", ROOT / "tests" / "reject" / name, check=False)
            output = done.stdout + done.stderr
            first = output.splitlines()[0]
            self.assertIn(f"error[{code}]", first, name)
            self.assertIn(place, first, name)
            self.assertNotIn("__task", output, name)
            self.assertEqual(output.count("error["), 1, name)

    def agree(self, fixture, expected):
        interpreter = [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line]
        for line in expected: self.assertIn(line, interpreter)
        with tempfile.TemporaryDirectory() as folder:
            native = build(fixture, Path(folder) / "native", "--target", "native")
            self.assertEqual(run(native / "program").stdout.splitlines(), interpreter, "native")
            for backend in ("clang", "direct"):
                wasm = build(fixture, Path(folder) / backend, "--target", "wasm", "--wasm-backend", backend)
                self.assertEqual(run("node", ROOT / "runtime/js/wasm-call.mjs", wasm, "__run").stdout.splitlines(), interpreter, backend)

    def test_selected_error_is_the_lowest_failing_spawn_index(self):
        expected = (1, "10\nstep two failed\n")
        with tempfile.TemporaryDirectory() as folder:
            native = build(SELECTED, Path(folder) / "native", "--target", "native")
            done = run(native / "program", check=False)
            self.assertEqual((done.returncode, done.stdout + done.stderr), expected, "native")
            for backend in ("clang", "direct"):
                wasm = build(SELECTED, Path(folder) / backend, "--target", "wasm", "--wasm-backend", backend)
                done = run("node", ROOT / "runtime/js/wasm-call.mjs", wasm, "__run", check=False)
                self.assertEqual((done.returncode, done.stdout + done.stderr), expected, backend)
        done = uni("run", SELECTED, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertTrue((done.stdout + done.stderr).startswith(expected[1]), done.stdout + done.stderr)

    def test_embedded_tests_pass(self):
        uni("test", FIXTURE)

    def test_user_code_never_writes_a_cancel_token(self):
        for name in ("cancel-token-assigned.crk", "cancel-token-mut-lent.crk"):
            done = uni("check", ROOT / "tests" / "reject" / name, check=False)
            self.assertIn("error[E110]: Cannot mutate cancel token 'cancel'", done.stdout + done.stderr, name)

    def test_every_assigned_code_has_a_rejection(self):
        codes = set()
        for path in REJECTS:
            expected = path.read_text().splitlines()[0].removeprefix("// expect: ")
            done = uni("check", path, check=False)
            self.assertNotEqual(done.returncode, 0, path.name)
            self.assertIn(f"error[{expected}]", done.stdout + done.stderr, path.name)
            self.assertRegex(expected, r"E30[0-9]", path.name)
            codes.add(expected)
        self.assertLessEqual({"E300", "E301", "E302", "E303", "E306", "E307"}, codes)

    def test_a_program_without_tasks_never_loads_the_rewrite(self):
        probe = ("import sys; sys.argv = ['crank', 'check', sys.argv[1]]; import runpy\n"
                 "try: runpy.run_path(sys.argv[0] if False else 'crank', run_name='__main__')\n"
                 "except SystemExit: pass\n"
                 "print('crank_lang.frontend.task_forms' in sys.modules)")
        self.assertEqual(run(sys.executable, "-c", probe, PLAIN).stdout.splitlines()[-1], "False")
        self.assertEqual(run(sys.executable, "-c", probe, FIXTURE).stdout.splitlines()[-1], "True")


if __name__ == "__main__":
    unittest.main()
