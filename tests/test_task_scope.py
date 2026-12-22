"""Slice C1 of docs/design/concurrency-design.md on the four backends."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
PROGRAM = "program.exe" if WINDOWS else "program"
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
EXECUTOR = ROOT / "tests" / "pass" / "task-executor.crk"
LENT = ROOT / "tests" / "pass" / "task-lent-places.crk"
SHARING = ROOT / "tests" / "pass" / "task-sharing.crk"
ARENA_OWNERS = ROOT / "tests" / "pass" / "task-arena-owners.crk"
CONSTANTS = ROOT / "tests" / "pass" / "task-constant-views.crk"
ELEMENTS = ROOT / "tests" / "pass" / "task-elements.crk"
ARENA_RACE = ROOT / "tests" / "reject" / "spawn-release-block.crk"
OWNER_RESULTS = ROOT / "tests" / "pass" / "task-owner-results.crk"
HIDDEN = ROOT / "tests" / "pass" / "task-hidden-calls.crk"
NESTED = ROOT / "tests" / "pass" / "task-nested.crk"
NESTED_BESIDE = ROOT / "tests" / "pass" / "task-nested-beside.crk"
SPLIT = ROOT / "tests" / "pass" / "views-split-mut.crk"
SCALAR_REF = ROOT / "tests" / "pass" / "task-closure-scalar-ref.crk"
SPLIT_LOCAL = ROOT / "tests" / "pass" / "views-split-mut-local.crk"
SPLIT_AGAIN = ROOT / "tests" / "pass" / "views-split-mut-local-again.crk"
SPLIT_REJECTS = sorted((ROOT / "tests" / "reject").glob("views-split-mut-*.crk"))
# docs/design/shared-atomics-design.md section 7: each fixture and its output at ROUNDS = 100000.
SHARED_CELLS = {"shared-cell-two-writers": "200000", "shared-cell-writer-and-reader": "99999",
                "shared-cell-readers-spawner-stores": "true", "shared-cell-in-record": "1"}
PLAIN_COUNTER = """
import "base:mem"
import "base:ptr"
import "base:atomic"
error Error { include task.Error, include mem.Error, include mem.ArenaError }
// Both tasks wait at a relaxed barrier, so the caller cannot run them one after the other: they
// run on two threads. The second to arrive then writes only after the first has written, so
// ThreadSanitizer sees the two plain writes apart in time; relaxed atomics order nothing for it.
fn bump(arrived: ref atomic.AtomicCell(i64), wrote: ref atomic.AtomicCell(i64), at: usize, n: i64) {
    let turn = atomic.wrapping_add(i64, arrived, 1, atomic.MemoryOrder.relaxed)
    while atomic.load(i64, arrived, atomic.MemoryOrder.relaxed) < 2 {}
    if turn == 1 { while atomic.load(i64, wrote, atomic.MemoryOrder.relaxed) < 1 {} }
    for i in 0..n { unsafe { let p = ptr.from_address(i64, at) ptr.write(p, ptr.read(p) + 1) } }
    atomic.store(i64, wrote, 1, atomic.MemoryOrder.relaxed)
}
fn run(ex: task.Executor) -> Error!void {
    mut c: i64 = 0
    mut at: usize = 0
    unsafe { at = ptr.address(ptr.of_mut(mut c)) }
    let arrived = atomic.cell(i64, 0)
    let wrote = atomic.cell(i64, 0)
    try task_scope tasks = task.scope(ex, task.Policy.join_all) {
        let a = try spawn tasks, bump(arrived, wrote, at, 100000)
        let b = try spawn tasks, bump(arrived, wrote, at, 100000)
    }
    print(c > 0)
}
fn main(host: Host) { run(task.parallel(host)) catch |e| print(error_message(e)) }
"""
SWITCHED_OFF = ("import sys, crank; from crank_lang.semantics import drop_calls; "
                "drop_calls.why_on_caller = lambda *_: None; crank.main()")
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


def pool_symbols(native):
    # PE executables usually omit their symbol table. Read the actual
    # input objects instead, excluding references from other units.
    if WINDOWS:
        objects = sorted((native / ".native-cache").glob("*.o"))
        if not objects:
            raise AssertionError("no COFF objects for the task pool check")
        symbols = run("llvm-nm", "--defined-only", *objects).stdout
    else:
        symbols = run("nm", native / PROGRAM).stdout
    suffix = " _uni_pool" if sys.platform == "darwin" else " uni_pool"
    return [line.split()[-2] for line in symbols.splitlines() if line.endswith(suffix)]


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

    def test_fail_fast_tasks_give_back_owners(self):
        self.agree(OWNER_RESULTS, ["26 0 0", "0"])

    def test_storage_shared_under_the_rules_is_free_of_data_races(self):
        for fixture in (SHARING, SHARED, VIEWS, EXECUTOR, LENT, CONSTANTS, ELEMENTS, NESTED):
            with self.subTest(fixture.name): self.race_free(fixture)

    def test_views_of_constants_agree(self):
        self.agree(CONSTANTS, ["8000 28800 20800", "3 5600 30400"])

    def test_elements_of_one_array_agree(self):
        self.agree(ELEMENTS, ["1500 3000 4500 6000", "7500 9000 10505 1500 12000 13500"])

    def test_the_code_beside_a_task_stays_out_of_its_arena(self):
        self.agree(ARENA_OWNERS, ["0 3", "live 0"])
        with tempfile.TemporaryDirectory() as folder:
            uni("build", "-o", Path(folder) / "kept", "--target", "native", "--threads", "4", ARENA_OWNERS)
            tasks, report = self.beside(Path(folder) / "kept")
            self.assertEqual((tasks, report), (4, ""))
            # The same run without the check, on a refused program: it has to see the race.
            unchecked = ("import sys; sys.path.insert(0, '.')\n"
                         "from crank_lang.semantics.arena_provenance import TaskAllocators\n"
                         "TaskAllocators.held = lambda *_: None\nimport crank; crank.run()")
            run(sys.executable, "-c", unchecked, "build", "-o", Path(folder) / "race", "--target", "native", "--threads", "4", ARENA_RACE)
            tasks, report = self.beside(Path(folder) / "race")
            self.assertEqual(tasks, 1)
            self.assertIn("data race", report)

    def test_a_task_with_its_own_scope_runs_beside_the_caller(self):
        self.agree(NESTED_BESIDE, ["576841 447239"])
        with tempfile.TemporaryDirectory() as folder:
            uni("build", "-o", Path(folder) / "nested", "--target", "native", "--threads", "4", NESTED_BESIDE)
            self.assertEqual(self.beside(Path(folder) / "nested"), (1, ""))

    def beside(self, native):
        """Runs each lone task of a build on a thread of its own until its result is read, under ThreadSanitizer.

        The rules allow that. The pool does not do it: the caller waits for a batch before it goes on, so
        the ordinary build hides a race between a task and the code after its spawn. Returns the number of
        such tasks and the report of the race."""
        tasks = 0
        for path in sorted((native / ".native-cache").glob("*.c")):
            text = re.sub(r"\n#line [^\n]*", "", path.read_text())
            while group := re.search(r"if \((u_\w+)\) uni_task_group\((u_task_group_\d+), 1, \1\);\n\s*(u_\w+) = (u_task_frame_\d+)\.result;\n\s*#endif", text):
                executor, batch, local, frame = group.groups()
                read = re.compile(rf"\n[^\n]*\b{local}\b").search(text, group.end())
                text = (f"{text[:group.start()]}pthread_t beside_{tasks}; "
                        f"if ({executor}) pthread_create(&beside_{tasks}, 0, (void *(*)(void *)){batch}[0]->run, {batch}[0]);"
                        f"\n#endif{text[group.end():read.start()]}\nif ({executor}) pthread_join(beside_{tasks}, 0); "
                        f"{local} = {frame}.result;{text[read.start():]}")
                tasks += 1
            path.write_text(text)
        done = self.sanitized(native)
        return tasks, done.stderr

    def test_threaded_native_matches_the_sequential_executor(self):
        self.agree(PARALLEL, ["fan 4359862068", "failing -1", "many 80630561998"])
        interpreter = [line for line in uni("run", PARALLEL).stdout.splitlines() if "interpreter steps" not in line]
        with tempfile.TemporaryDirectory() as folder:
            for threads in ("1", "4"):
                native = build(PARALLEL, Path(folder) / threads, "--target", "native", "--threads", threads)
                self.assertIn("uni_task_group(u_task_group", "".join(p.read_text() for p in (native / ".native-cache").glob("*.c")))
                self.assertEqual(run(native / PROGRAM).stdout.splitlines(), interpreter, threads)
                # Darwin prefixes C symbols and initializes pthread locks
                # with nonzero signatures, placing the pool in __DATA,__data.
                darwin = sys.platform == "darwin"
                pools = pool_symbols(native)
                self.assertEqual(len(pools), 1, "one pool definition per program")
                self.assertIn(pools[0], ("D", "d") if darwin else ("B", "b"))
            for fixture in (FIXTURE, SELECTED, ARGUMENTS):
                plain = build(fixture, Path(folder) / "plain", "--target", "native")
                threaded = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
                expected = run(plain / PROGRAM, check=False)
                done = run(threaded / PROGRAM, check=False)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (expected.returncode, expected.stdout, expected.stderr), fixture.name)

    def test_without_the_capability_no_task_reaches_the_pool(self):
        for source in (PARALLEL.read_text().replace("task.parallel(host)", "task.sequential()"), ARGUMENTS.read_text()):
            with tempfile.TemporaryDirectory() as folder:
                fixture = Path(folder) / "sequential.crk"
                fixture.write_text(source)
                native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
                text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
                executors = re.findall(r"uni_task_group\(u_task_group\w*, \d+, (u_\w+)\)", text)
                for executor in set(executors): self.assertRegex(text, rf"uni_u8 {executor} = u_\w+;")
                self.assertEqual(run(native / PROGRAM).stdout.splitlines(),
                                 [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line])

    def test_only_primitive_arrays_get_the_scalar_argument_rule(self):
        from crank_lang.frontend.frontend import BOOL, TASK_CANCEL, TASK_EXECUTOR, Ty
        from crank_lang.frontend.task_forms import _scalar_array

        for elem in (BOOL, Ty("f64"), Ty("i64"), Ty("array", Ty("u8"), 4)):
            self.assertTrue(_scalar_array(Ty("array", elem, 2)))
        for elem in (TASK_CANCEL, TASK_EXECUTOR, Ty("slice", Ty("u8")), Ty("buffer", Ty("i64")), Ty("Item")):
            self.assertFalse(_scalar_array(Ty("array", elem, 2)))

    def test_fixed_array_tasks_copy_before_inline_effects(self):
        fixture = ROOT / "tests" / "fixtures" / "task-array-values.crk"
        tasks = json.loads(uni("effects", fixture).stdout)["tasks"]
        self.assertEqual([(t["task"], t["runs"]) for t in tasks],
                         [("first", "pool"), ("second", "pool"), ("third", "caller")])
        self.assertIn("print", tasks[2]["because"])
        # The third spawn changes the original array before the batch runs.
        # The first frame holds the old elements, even in a threaded build.
        with tempfile.TemporaryDirectory() as folder:
            for name, options in (("pool", ()), ("limited", ("--memory-limit", "1MiB"))):
                native = build(fixture, Path(folder) / name, "--target", "native", "--threads", "2", *options)
                # UNI_MEMORY_LIMIT disables the pool at preprocessing time.
                self.assertEqual(len(pool_symbols(native)), int(name == "pool"))
                self.assertEqual(run(native / PROGRAM).stdout.splitlines(), ["inline 24", "45"])

    def test_array_arguments_can_reach_a_worker(self):
        # The caller runs the first task. Only a worker can release it.
        source = """import "base:atomic"
error Error { include task.Error }
fn ready(flag: ref atomic.AtomicCell(i64), work: [2]i64) -> i64 {
    if work[0] == 0 {
        while atomic.load(i64, flag, atomic.MemoryOrder.relaxed) == 0 {}
    } else {
        atomic.store(i64, flag, 1, atomic.MemoryOrder.relaxed)
    }
    return work[1]
}
fn main(host: Host) -> Error!void {
    let flag = atomic.cell(i64, 0)
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let first = try spawn tasks, ready(flag, [2]i64 { 0, 17 })
        let second = try spawn tasks, ready(flag, [2]i64 { 1, 25 })
        print(try task.join(move first) + try task.join(move second))
    }
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "array-worker.crk"
            fixture.write_text(source)
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "2")
            done = subprocess.run([str(native / PROGRAM)], capture_output=True, text=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.splitlines(), ["42"])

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

fn fan(executor: task.Executor, base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
        let a = try spawn tasks, sq(base)
        let b = try spawn tasks, sq(base + 1)
        let c = try spawn tasks, spin(base)
        let d = try spawn tasks, spin(base + 1)
        total = try task.join(move a) + try task.join(move b) + try task.join(move c) + try task.join(move d)
    }
    return total
}

fn main(host: Host) {
    let executor = task.parallel(host)
    print("fan", fan(executor, 40) catch -1)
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
            self.assertEqual(run(native / PROGRAM).stdout, "fan 4883\n")

    def test_allocating_and_closure_spawns_run_on_the_pool(self):
        expected = ["owned 308", "moved 4494", "closures 567590"]
        self.agree(ALLOCATING, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(ALLOCATING, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 3, "owned results, moved arguments and closures")
            self.assertEqual(run(native / PROGRAM).stdout.splitlines(), expected)

    def test_a_reader_of_a_lent_buffer_can_spawn(self):
        self.assertEqual(self.batches(ROOT / "tests" / "pass" / "task-readonly-buffer.crk"), [2])

    def batches(self, fixture, *flags):
        """The pooled batch sizes of the threaded build, after it and every backend agreed on the output."""
        expected = [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line]
        self.agree(fixture, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4", *flags)
            self.assertEqual(run(native / PROGRAM).stdout.splitlines(), expected)
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            return sorted(int(size) for size in re.findall(r"uni_task_group\(u_task_group\w*, (\d+), u_\w+\)", text))

    def test_tasks_with_scopes_and_buffers_of_their_own_go_to_the_pool(self):
        self.assertEqual(self.batches(NESTED), [2, 2, 2])

    def test_the_parts_of_split_mut_go_to_the_pool(self):
        self.agree(SPLIT, ["[1, 1, 2, 2, 3, 3, 4, 4]"])
        self.assertEqual(self.batches(SPLIT), [2, 2])
        self.race_free(SPLIT)

    def test_a_scalar_read_through_ref_captures_is_free_again_after_the_joins(self):
        self.agree(SCALAR_REF, ["1", "joined 1000 2000 3", "4"])
        self.race_free(SCALAR_REF)

    def test_the_parts_of_a_local_split_go_to_the_pool(self):
        self.agree(SPLIT_LOCAL, ["[1, 1, 1, 1, 2, 2, 2, 2]"])
        self.assertEqual(self.batches(SPLIT_LOCAL), [2])
        self.race_free(SPLIT_LOCAL)

    def test_the_parts_of_a_part_of_a_local_split_go_to_the_pool(self):
        self.agree(SPLIT_AGAIN, ["[11, 12, 13, 13, 4, 4, 4, 4]"])
        self.assertEqual(self.batches(SPLIT_AGAIN), [4])
        self.race_free(SPLIT_AGAIN)

    def test_a_part_of_a_split_has_one_holder(self):
        self.assertGreaterEqual(len(SPLIT_REJECTS), 8)
        for path in SPLIT_REJECTS:
            expected = path.read_text().splitlines()[0].removeprefix("// expect: ")
            done = uni("check", path, check=False)
            self.assertNotEqual(done.returncode, 0, path.name)
            self.assertIn(f"error[{expected}]", done.stdout + done.stderr, path.name)

    def test_tasks_that_only_read_the_same_storage_stay_together(self):
        self.assertEqual(self.batches(VIEWS), [1] * 8 + [2, 3, 4])

    def test_a_statement_lowering_replaces_waits_for_the_batch(self):
        self.assertEqual(self.batches(LOWERED), [2] * 5)

    def test_tasks_with_arenas_of_their_own_stay_together(self):
        # both() and own_arenas(): each spawn has an arena of its own or uses the system heap.
        self.assertEqual(self.batches(SHARED), [1] * 6 + [2, 5])
        self.batches(SHARED, "--memory-limit", "1MiB")

    def test_the_executor_decides_who_runs_the_tasks(self):
        self.assertEqual(self.batches(EXECUTOR), [1, 1, 2, 2, 4])

    def test_lent_places_change_on_the_pool(self):
        self.assertEqual(self.batches(LENT), [4, 9])

    def test_observable_effects_stay_on_the_caller(self):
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

fn fan(executor: task.Executor, base: i64) -> Error!i64 {
    mut total: i64 = 0
    mut seen: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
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

fn main(host: Host) {
    let executor = task.parallel(host)
    print("fan", fan(executor, 5) catch -1)
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "effects.crk"
            fixture.write_text(source)
            expected = ["noisy 5", "noisy 6", "fan 26"]
            self.agree(fixture, expected)
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(re.findall(r"uni_task_group\(u_task_group\w*, (\d+),", text), ["1"], "only the fold")
            self.assertEqual(run(native / PROGRAM).stdout.splitlines(), expected)

    def test_a_task_whose_drop_prints_stays_on_the_caller(self):
        expected = uni("run", DROP_OUTPUT).stdout.splitlines()
        self.assertEqual([line for line in expected if line.startswith("drop")], [f"drop {i}" for i in range(1, 10)])
        self.agree(DROP_OUTPUT, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(DROP_OUTPUT, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            for _ in range(5): self.assertEqual(run(native / PROGRAM).stdout.splitlines(), expected)
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            # The two quiet tasks of mixed() are the only batch left.
            self.assertEqual(set(re.findall(r"uni_task_group\(u_task_group\w*, (\d+), u_\w+\)", text)), {"2"})

    def test_a_loop_in_a_closure_argument_sends_the_spawn_to_the_pool(self):
        source = """error Error { include task.Error }
fn apply(x: i64, f: ref fn(i64) -> i64) -> Error!i64 {
    return f(x)
}

fn fan(executor: task.Executor, base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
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

fn main(host: Host) {
    let executor = task.parallel(host)
    print("fan", fan(executor, 40) catch -1)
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
            self.assertEqual(run(native / PROGRAM).stdout, "fan 862\n")

    def test_bounded_channel_ends_run_as_one_pool_batch(self):
        for name in ("sync-channel-tasks.crk", "sync-channel-typed.crk", "sync-channel-blocks.crk",
                     "sync-channel-multi.crk", "sync-channel-shared.crk",
                     "sync-channel-shared-records.crk", "sync-channel-shared-blocks.crk",
                     "sync-channel-multi-records.crk", "sync-channel-multi-blocks.crk"):
            with self.subTest(name):
                fixture = ROOT / "tests" / "pass" / name
                self.assertEqual(self.batches(fixture), [2])
                self.race_free(fixture)

    def test_private_record_channel(self):
        # Exercise the real private SPSC helpers without exporting them to client code.
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "records.crk"
            fixture.write_text((ROOT / "core/sync.crk").read_text() + "\n" +
                               (ROOT / "tests/fixtures/sync-channel-records.crk").read_text())
            done = uni("test", fixture, "--backend", "all")
            self.assertNotIn("SKIP", done.stdout)
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertRegex(text, r"uni_task_group\(u_task_group_\d+, 2,")
            self.assertEqual(run(native / PROGRAM).stdout, "0\n")
            done = self.sanitized(native)
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout, "0\n")

    def test_shared_cells_agree_on_four_backends(self):
        for name, _ in SHARED_CELLS.items():
            with self.subTest(name):
                fixture = ROOT / "tests" / "pass" / f"{name}.crk"
                self.agree(fixture, [fixture.read_text().splitlines()[0].removeprefix("// expect: ")])

    def test_shared_cells_are_free_of_data_races(self):
        """Tasks that share a cell by ref run on the pool and ThreadSanitizer stays silent."""
        for name, expected in SHARED_CELLS.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / f"{name}.crk"
                source.write_text((ROOT / "tests" / "pass" / f"{name}.crk").read_text()
                                  .replace("const ROUNDS: i64 = 1000\n", "const ROUNDS: i64 = 100000\n"))
                native = build(source, Path(folder) / "threaded", "--target", "native", "--threads", "4")
                text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
                self.assertIn("uni_task_group(u_task_group", text)
                done = self.sanitized(native)
                self.assertNotIn("ThreadSanitizer", done.stderr)
                self.assertEqual(done.stdout.splitlines(), [expected])

    def test_a_spin_on_a_shared_cell_ends(self):
        """A release build may not hoist the load out of the loop of a task that waits for another's store:
        a ref to a cell is no promise that it does not change. A hoisted load spins until the timeout.
        Link-time optimization inlines the load into the loop; a plain read there hangs, checked by hand."""
        fixture = ROOT / "tests" / "pass" / "shared-cell-spin.crk"
        self.agree(fixture, ["true"])
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "spin.crk"
            source.write_text(fixture.read_text().replace("const ROUNDS: i64 = 1000\n", "const ROUNDS: i64 = 50000000\n"))
            if shutil.which("lld-link" if WINDOWS else "ld.lld") is None: self.skipTest("no LLD for thin LTO")
            native = build(source, Path(folder) / "threaded", "--target", "native", "--release", "--native-lto", "thin",
                           "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertIn("uni_task_group(u_task_group", text)
            done = subprocess.run([str(native / PROGRAM)], capture_output=True, text=True, timeout=30)
            self.assertEqual(done.stdout.splitlines(), ["true"])

    def test_a_plain_counter_on_two_threads_is_reported(self):
        """The control of the test above: without it a silent ThreadSanitizer proves nothing.
        Unsafe code stays on the caller, so the decision is switched off to put the tasks on the pool."""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "plain-counter.crk"
            source.write_text(PLAIN_COUNTER)
            run(sys.executable, "-c", SWITCHED_OFF, "build", "-o", Path(folder) / "threaded", "--target", "native",
                "--threads", "4", source)
            done = self.sanitized(Path(folder) / "threaded")
            self.assertIn("WARNING: ThreadSanitizer: data race", done.stderr)

    def test_threaded_allocation_is_free_of_data_races(self):
        self.race_free(ALLOCATING)

    def race_free(self, fixture):
        """ThreadSanitizer over the threaded build. Skipped where Clang has no TSan runtime."""
        expected = [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line]
        with tempfile.TemporaryDirectory() as folder:
            done = self.sanitized(build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4"))
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.stdout.splitlines(), expected)

    def sanitized(self, native):
        if WINDOWS:
            self.skipTest("ThreadSanitizer requires a supported POSIX target")
        cache, program = native / ".native-cache", native / "tsan"
        compiled = subprocess.run(["clang", "-O1", "-g", "-fsanitize=thread", "-pthread", "-DUNI_THREADS=4", "-I", str(cache),
                                   *map(str, sorted(cache.glob("*.c"))), "-o", str(program), "-lm"],
                                  capture_output=True, text=True, timeout=120)
        if compiled.returncode:
            self.skipTest(f"no ThreadSanitizer: {compiled.stderr[:200]}")
        return subprocess.run([str(program)], capture_output=True, text=True, timeout=120, env={"TSAN_OPTIONS": "halt_on_error=1"})

    def test_effects_behind_calls_that_the_source_hides_stay_on_the_caller(self):
        """A trait method with the name of a function or a builtin, the methods of an iteration, a
        bounded generic, a closure and a Cleanup open an arena: only the batch without one is pooled."""
        expected = ["300 600 300 600", "1200 1500 300 600", "300 600 300 600", "300 600"]
        self.agree(HIDDEN, expected)
        with tempfile.TemporaryDirectory() as folder:
            native = build(HIDDEN, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(re.findall(r"uni_task_group\(u_task_group_\d+, (\d+)", text), ["2"])
            done = self.sanitized(native)
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.stdout.splitlines(), expected)

    def test_the_body_of_a_trait_method_decides(self):
        fixture = ROOT / "tests" / "pass" / "task-trait-methods.crk"
        self.assertEqual(self.batches(fixture), [2])
        with tempfile.TemporaryDirectory() as folder:
            self.assertNotIn("ThreadSanitizer", self.sanitized(build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")).stderr)

    def test_two_tasks_never_share_an_arena_slot(self):
        """The second line of defence: with the decision switched off, the same tasks open arenas
        on the pool, and the table still gives each arena a slot of its own."""
        with tempfile.TemporaryDirectory() as folder:
            switched_off = ("import sys, crank; from crank_lang.semantics import drop_calls; "
                            "drop_calls.why_on_caller = lambda *_: None; crank.main()")
            run(sys.executable, "-c", switched_off, "build", "-o", folder, "--target", "native", "--threads", "4", HIDDEN)
            text = "".join(p.read_text() for p in (Path(folder) / ".native-cache").glob("*.c"))
            self.assertIn("uni_task_group(u_task_group", text)
            done = self.sanitized(Path(folder))
            self.assertNotIn("ThreadSanitizer", done.stderr)
            self.assertEqual(done.returncode, 0)

    def test_the_first_trap_in_source_order_is_reported(self):
        """Tasks of one batch trap in any order of time; the report names the one that comes first."""
        source = """
fn spun(rounds: i64) -> i64 {
    mut sum: i64 = 0
    for i in 0..rounds { sum = (sum * 31 + i) % 1000003 }
    return sum
}
fn slow(values: ref [1]i64, i: usize) -> i64 { return spun(3000000) + values[i] }
fn quick(n: i64) -> i64 { return spun(1000) / (n - n) }
fn fine(n: i64) -> i64 { return spun(n) }
fn main(host: Host) -> task.Error!void {
    let values = [1]i64 { 1 }
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, fine(5000)
        let b = try spawn tasks, slow(values, 5)
        let c = try spawn tasks, quick(1)
        let d = try spawn tasks, quick(2)
        let e = try spawn tasks, quick(3)
        let f = try spawn tasks, fine(6000)
    }
}
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "trap-order.crk"
            fixture.write_text(source)
            for threads in ("2", "4"):
                native = build(fixture, Path(folder) / threads, "--target", "native", "--threads", threads)
                text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
                self.assertEqual(re.findall(r"uni_task_group\(u_task_group_\d+, (\d+)", text), ["6"])
                for _ in range(10):
                    done = run(native / PROGRAM, check=False)
                    self.assertIn("error[R004]: Index 5 is outside 0..0", done.stderr, threads)
                    self.assertEqual(done.stderr.count("error["), 1, threads)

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
            self.assertEqual(run(native / PROGRAM).stdout.splitlines(), expected)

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
            return f"""fn fan{width}(executor: task.Executor, base: i64) -> Error!i64 {{
    mut total: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {{
{spawns}
        total = {joins}
    }}
    return total
}}
"""
        source = f"error Error {{ include task.Error }}\n\nfn mid(x: i64) -> i64 {{\n    return {terms}\n}}\n\n{fan(2)}\n{fan(4)}\nfn main(host: Host) {{\n    let executor = task.parallel(host)\n    print(\"pair\", fan2(executor, 1000) catch -1)\n    print(\"wide\", fan4(executor, 1000) catch -1)\n}}\n"
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "batch.crk"
            fixture.write_text(source)
            plain = build(fixture, Path(folder) / "plain", "--target", "native")
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            text = "".join(p.read_text() for p in (native / ".native-cache").glob("*.c"))
            self.assertEqual(text.count("uni_task_group(u_task_group"), 1, "only the run of four is pooled")
            self.assertEqual(run(native / PROGRAM).stdout, run(plain / PROGRAM).stdout)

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

export fn fan(executor: task.Executor, base: i64) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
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
            fixture.write_text('import fanlib.{fan}\n\nfn main(host: Host) {\n    print("fan", fan(task.parallel(host), 3) catch -1)\n}\n')
            self.agree(fixture, ["fan 41"])
            native = build(fixture, Path(folder) / "threaded", "--target", "native", "--threads", "4")
            self.assertEqual(run(native / PROGRAM).stdout, "fan 41\n")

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
            self.assertEqual(run(native / PROGRAM).stdout.splitlines(), interpreter, "native")
            for backend in ("clang", "direct"):
                wasm = build(fixture, Path(folder) / backend, "--target", "wasm", "--wasm-backend", backend)
                self.assertEqual(run("node", ROOT / "runtime/js/wasm-call.mjs", wasm, "__run").stdout.splitlines(), interpreter, backend)

    def test_selected_error_is_the_lowest_failing_spawn_index(self):
        expected = (1, "10\nstep two failed\n")
        with tempfile.TemporaryDirectory() as folder:
            native = build(SELECTED, Path(folder) / "native", "--target", "native")
            done = run(native / PROGRAM, check=False)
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



class TaskPropertyTest(unittest.TestCase):
    """task.Givable and task.Shareable (T-5 of docs/design/threads-and-task-io.md)."""
    def test_derived_from_fields_on_four_backends(self):
        done = uni("test", ROOT / "tests" / "pass" / "task-givable.crk", "--backend", "all")
        self.assertEqual(done.stdout.count("1/1 tests passed"), 4, done.stdout)

    def test_rejections_name_the_property_and_field(self):
        reject = ROOT / "tests" / "reject"
        expected = {"spawn-c-pointer-nested-field": "E304]: Outer is not task.Givable: field inner.p is a C pointer",
                    "spawn-c-pointer-in-record": "E304]: Box is not task.Givable: field p is a C pointer",
                    "spawn-c-pointer-in-enum": "E304]: Maybe is not task.Givable: variant Some is a C pointer",
                    "spawn-c-function": "E304]: CFn(fn(i32) -> i32) is not task.Givable: it is a C function",
                    "spawn-stream-in-record": "E172]: Cannot use log while task a has it: Log is not task.Shareable, "
                                              "field out is Stream, which has a position",
                    "spawn-stream-twice": "E172]: Cannot use out while task a has it: Stream is not task.Shareable, it has a position"}
        for name, message in expected.items():
            with self.subTest(name):
                done = uni("check", reject / f"{name}.crk", check=False)
                self.assertIn(message, done.stdout + done.stderr)

    def test_bounds_and_hand_written_impls(self):
        done = uni("test", ROOT / "tests" / "pass" / "task-property-bounds.crk", "--backend", "all")
        self.assertEqual(done.stdout.count("1/1 tests passed"), 4, done.stdout)
        reject = ROOT / "tests" / "reject"
        expected = {"givable-bound": "E223]: Handle is not task.Givable: field p is a C pointer",
                    "shareable-bound": "E223]: Log is not task.Shareable: field out is Stream, which has a position",
                    "givable-hand-written": "E238]: task.Givable is derived by the compiler from the fields of Handle",
                    "spawn-context-lent": "E304]: A context value is not task.Givable",
                    "spawn-view-of-temporary": "E304]: This value is not task.Givable",
                    "spawn-c-slice": "E304]: A slice from c.slice_from is not task.Givable"}
        for name, message in expected.items():
            with self.subTest(name):
                done = uni("check", reject / f"{name}.crk", check=False)
                self.assertIn(message, done.stdout + done.stderr)

    def test_shipped_givable_impl_stops_the_pointer_search(self):
        from crank_lang.frontend.c_interop import NON_NULL_POINTER_TYPES
        from crank_lang.frontend.frontend import Node, Ty
        from crank_lang.semantics.task_loans import TaskTypes
        pointer = Ty(sorted(NON_NULL_POINTER_TYPES)[0], args=(Ty("u8"),))
        field = Node("field", None, "p", [], {"type": pointer})
        records = {"Handle": Node("type", None, "Handle", [field], {}), "Outer": Node("type", None, "Outer", [
            Node("field", None, "inner", [], {"type": Ty("Handle")})], {})}
        self.assertEqual(TaskTypes(records, {}).holds(Ty("Outer"), TaskTypes.pointer), pointer)
        self.assertIsNone(TaskTypes(records, {}, givable={"Handle"}).holds(Ty("Outer"), TaskTypes.pointer))
        records["Handle"].attrs["givable"] = True  # what mark_shareable sets for impl task.Givable in core: or base:
        self.assertIsNone(TaskTypes(records, {}).holds(Ty("Outer"), TaskTypes.pointer))

    def test_host_marks_its_shareable_tokens_in_base_task(self):
        host = (ROOT / "core" / "host.crk").read_text()
        self.assertIn("impl task.Shareable for DirectoryAccess {}", host)
        self.assertNotIn("trait Shareable", host)


if __name__ == "__main__":
    unittest.main()
