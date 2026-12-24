"""The module schedule: its order, its cycles, and the same answers from one process and from several."""
from pathlib import Path
from types import SimpleNamespace
import multiprocessing
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from fresh_process import FreshProcessCase
from crank_lang.frontend.frontend import Fault, _TASK_FORMS_PARSED  # noqa: E402
from crank_lang.incremental import module_schedule  # noqa: E402
from crank_lang.incremental.module_cache import CachedStore, Miss, differences  # noqa: E402
from crank_lang.incremental.module_schedule import (  # noqa: E402
    ModuleGraph, ParallelStore, ScheduledStore, WorkerFailed, check_parallel, compiler_graph, import_graph, makespan, schedule)
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402
from crank_lang.ir import parallel_verify  # noqa: E402
from test_module_store import DEEP, MAIN, MIDDLE, shown, whole  # noqa: E402

APPLICATIONS = ("csv_counts", "crank_http", "graph_analyzer")


def graph(edges):
    """A graph of names; a file that only occurs as a target reads nothing."""
    files = dict.fromkeys([*edges, *(target for targets in edges.values() for target in targets)])
    return ModuleGraph(Path("main"), {Path(file): file for file in files},
                       {Path(file): tuple(map(Path, edges.get(file, ()))) for file in files})


def shape(plan):
    return [["+".join(map(str, plan.units[at].modules)) for at in frontier] for frontier in plan.frontiers]


class ScheduleTests(FreshProcessCase):
    def test_a_module_stands_right_after_its_last_dependency(self):
        plan = schedule(graph({"main": "zab", "a": "c", "b": "c", "z": "", "c": ""}))
        self.assertEqual(shape(plan), [["c", "z"], ["a", "b"], ["main"]])
        self.assertEqual([unit.depends for unit in plan.units], [(), (), (0,), (0,), (1, 2, 3)])
        self.assertEqual(plan.cycles, ())

    def test_a_cycle_is_one_unit_and_the_rest_keeps_its_order(self):
        plan = schedule(graph({"main": "xs", "x": "y", "y": "wz", "z": "x", "s": "s", "w": ""}))
        self.assertEqual(shape(plan), [["s", "w"], ["x+y+z"], ["main"]])
        self.assertEqual(plan.cycles, ((Path("s"),), (Path("x"), Path("y"), Path("z"))))
        self.assertEqual(plan.units[2].depends, (1,))

    def test_random_graphs_in_any_order_of_discovery(self):
        pick = random.Random(5)
        for case in range(150):
            files = [f"f{at:02}" for at in range(pick.randrange(1, 13))]
            edges = {file: [target for target in files if pick.random() < pick.choice((0.05, 0.2))] for file in files}
            plan = schedule(graph(edges))
            mixed = {file: pick.sample(edges[file], len(edges[file])) for file in pick.sample(files, len(files))}
            with self.subTest(case, edges=edges):
                self.assertEqual(schedule(graph(mixed)), plan)
                reach = {file: set(edges[file]) for file in files}
                for middle in files:
                    for file in files:
                        if middle in reach[file]: reach[file] |= reach[middle]
                owner = {str(file): at for at, unit in enumerate(plan.units) for file in unit.modules}
                self.assertEqual(sorted(owner), files)
                for file in files:
                    for other in files:
                        same = file == other or other in reach[file] and file in reach[other]
                        self.assertEqual(owner[file] == owner[other], same)
                    self.assertEqual(plan.units[owner[file]].cyclic, file in reach[file])
                for at, unit in enumerate(plan.units):
                    self.assertEqual(set(unit.depends), {owner[target] for file in unit.modules for target in edges[str(file)]} - {at})
                    self.assertEqual(unit.frontier, max((plan.units[held].frontier + 1 for held in unit.depends), default=0))
                    self.assertTrue(all(held < at for held in unit.depends))

    def test_a_deep_chain_needs_no_recursion(self):
        plan = schedule(graph({f"f{at:05}": [f"f{at + 1:05}"] for at in range(3000)}))
        self.assertEqual(len(plan.frontiers), 3001)

    def test_makespan(self):
        plan = schedule(graph({"main": "ab", "a": "c", "b": "c"}))  # c, a, b, main
        cost = [1.0, 2.0, 5.0, 1.0]
        self.assertEqual([makespan(plan, cost, count) for count in (1, 2, 8)], [9.0, 7.0, 7.0])
        # The second worker decodes c. The one that checks main then needs the module of the other.
        self.assertEqual(makespan(plan, cost, 2, decode=[0.5, 0.25, 0.25, 0.0]), 7.75)


class Project(FreshProcessCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.entry = self.folder / "main.crk"

    def write(self, **files):
        for name, text in files.items(): (self.folder / f"{name}.crk").write_text(text)


class CompilerGraphTests(Project):
    def test_real_programs_have_every_dependency_and_the_same_answers(self):
        for name in APPLICATIONS:
            with self.subTest(name):
                entry = ROOT / "applications" / name / "main.crk"
                store, plain = ScheduledStore(entry), ModuleStore(entry)
                found, expected = store.check_modules(), plain.check_modules()
                self.assertEqual(store.unscheduled, [])
                self.assertEqual({path: set(module.direct) for path, module in plain.modules.items()},
                                 {path: set(targets) for path, targets in store.graph.dependencies.items()})
                self.assertEqual(found.modules, [str(path) for unit in store.schedule.units for path in unit.modules])
                self.assertEqual(shown(found.warnings), shown(expected.warnings))
                self.assertEqual(sorted(found.modules), sorted(expected.modules))
                self.assertEqual(list(differences(store)), [])

    def test_import_statements_alone_miss_dependencies(self):
        entry = ROOT / "applications/csv_counts/main.crk"
        complete, written = compiler_graph(entry), import_graph(entry)
        self.assertTrue(complete.implicit)
        for importer, target in complete.implicit:
            self.assertNotIn(target, written.dependencies.get(importer, ()))
        for importer, targets in written.dependencies.items():
            self.assertLessEqual(set(targets), set(complete.dependencies[importer]))
        # A schedule without them finds modules unchecked when their importer starts.
        with patch.object(module_schedule, "compiler_graph", lambda path, *read: import_graph(path)):
            store = ScheduledStore(entry)
            store.check_modules()
        self.assertTrue(store.unscheduled)
        self.assertLessEqual(set(store.unscheduled), set(complete.implicit) | {(a, b) for a, targets in complete.dependencies.items() for b in targets})

    def test_the_order_is_the_same_in_any_folder_and_process(self):
        self.write(deep=DEEP, middle=MIDDLE, main=MAIN)
        other = self.folder / "a" / "copy"
        other.mkdir(parents=True)
        for file in self.folder.glob("*.crk"): shutil.copy(file, other)
        script = ("import sys\nfrom crank_lang.incremental.module_schedule import *\ngraph = compiler_graph(sys.argv[1])\n"
                  "print([(unit.frontier, unit.depends, [graph.names[file] for file in unit.modules]) for unit in schedule(graph).units])")
        printed = {subprocess.run([sys.executable, "-c", script, str(folder / "main.crk")], cwd=ROOT, check=True, text=True, capture_output=True,
                                  env={**os.environ, "PYTHONHASHSEED": seed}).stdout
                   for folder, seed in ((self.folder, "1"), (other, "2"))}
        self.assertEqual(len(printed), 1)
        self.assertIn("deep", printed.pop())

    def test_a_graph_leaves_no_trace_in_the_process(self):
        self.write(main="fn f(n: i32) -> i32 { return n }\nfn main() -> task.Error!void {\n"
                        "    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {\n"
                        "        let a = try spawn tasks, f(2)\n        print(try task.join(move a))\n    }\n}\n")
        before = _TASK_FORMS_PARSED[0]
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, before)
        for read in (compiler_graph, import_graph):
            _TASK_FORMS_PARSED[0] = False
            read(self.entry)
            self.assertFalse(_TASK_FORMS_PARSED[0])


class ScheduledStoreTests(Project):
    def test_edits_check_the_same_modules_again(self):
        self.write(deep=DEEP, middle=MIDDLE, main=MAIN)
        store, plain = ScheduledStore(self.entry), ModuleStore(self.entry)
        edits = (("", ""), ("return a }", "let r = a return r }"), ("return a }", "return b }"), ("a: i32, b: i32 }", "a: i32, b: i32, c: i32 }"),
                 ("SIZE: usize = 3", "SIZE: usize = 4"), ("", "// moved\n"))
        for old, new in edits:
            with self.subTest(new):
                self.write(deep=DEEP.replace(old, new, 1))
                found, expected = store.check(), plain.check()
                self.assertEqual((found.whole, sorted(found.modules)), (expected.whole, sorted(expected.modules)))
                self.assertEqual(shown(found.diagnostics), whole(self.entry))
                self.assertEqual(store.unscheduled, [])

    def test_a_cycle_gets_the_ordinary_diagnostic(self):
        self.write(main="import left.{a}\nimport free.{c}\nfn main() { print(a() + c()) }\n", free="pub fn c() -> i32 { return 1 }\n",
                   left="import right.{b}\npub fn a() -> i32 { return b() }\n", right="import left.{a}\npub fn b() -> i32 { return a() }\n")
        found = ScheduledStore(self.entry).check()
        self.assertEqual((found.whole, found.modules), ("import cycle", []))
        self.assertEqual([d.code for d in found.diagnostics], ["E201"])
        self.assertEqual(shown(found.diagnostics), whole(self.entry))
        with self.assertRaises(Fault): compiler_graph(self.entry)
        written = import_graph(self.entry)
        self.assertEqual([[written.names[file] for file in cycle] for cycle in schedule(written).cycles], [["left", "right"]])
        # The same store goes on once the cycle is gone.
        store = ScheduledStore(self.entry)
        self.assertEqual(store.check().whole, "import cycle")
        self.write(right="pub fn b() -> i32 { return 1 }\n")
        found = store.check()
        self.assertEqual((found.whole, found.diagnostics, len(found.modules)), (None, [], 4))

    def test_an_import_that_goes_away_is_no_hole(self):
        # main.crk still names core:bytes as below it from its last check.
        text = "pub fn f() -> i32 { return 1 }\n"
        self.write(main="import a.{f}\nfn main() { print(f()) }\n", a='import "core:bytes"\n' + text)
        store, plain = ScheduledStore(self.entry), ModuleStore(self.entry)
        self.assertEqual(store.check().modules, plain.check().modules)
        self.write(a=text)
        found, expected = store.check(), plain.check()
        self.assertEqual((found.whole, found.modules), (None, expected.modules))
        self.assertEqual(store.unscheduled, [])
        self.assertEqual([store.graph.names[unit.modules[0]] for unit in store.schedule.units], ["a", ""])

    def test_the_first_fault_does_not_depend_on_the_order(self):
        # z is imported first, but a comes first in the frontier.
        self.write(main="import z.{g}\nimport a.{f}\nfn main() { print(f() + g()) }\n",
                   a="pub fn f() -> i32 { return true }\n", z="pub fn g() -> i32 { return missing }\n")
        store = ScheduledStore(self.entry)
        self.assertEqual(shown(store.check().diagnostics), whole(self.entry))
        self.assertTrue(whole(self.entry))
        self.write(a="pub fn f() -> i32 { return 1 }\n", z="pub fn g() -> i32 { return 2 }\n")
        found = store.check()
        self.assertEqual((found.whole, found.diagnostics), (None, []))

    def test_a_missing_file_and_a_c_interface_need_the_whole_program(self):
        self.write(main="import gone.{f}\nfn main() { print(f()) }\n")
        self.assertEqual(shown(ScheduledStore(self.entry).check().diagnostics), whole(self.entry))
        with self.assertRaises(Fault): import_graph(self.entry)
        with self.assertRaises(WholeProgram): ScheduledStore(ROOT / "applications/reactor/worker.crk").check_modules()


def stored(store):
    """file -> the digest of its stored form."""
    return {path: getattr(module, "identity", None) or CachedStore._write(SimpleNamespace(_put=lambda name, text: None), module)
            for path, module in store.modules.items()}


def answer(found):
    return found.whole, found.modules, shown(found.diagnostics), shown(found.warnings)


class Workers(Project):
    def setUp(self):
        super().setUp()
        # The host may allow fewer, and these tests are about what the workers do.
        limit = patch.object(module_schedule, "_usable_cpus", lambda: 4)
        limit.start()
        self.addCleanup(limit.stop)

    def store(self, workers, entry=None):
        store = ParallelStore(entry or self.entry, workers)
        self.addCleanup(store.close)
        return store

    def wide(self, count=6, **changed):
        """count modules side by side above one, and the entry above them."""
        self.write(**{"base": "pub type P { a: i32 }\npub fn base(p: P) -> i32 { return p.a }\n",
                      **{f"w{at}": f"import base.{{P, base}}\npub fn w{at}(n: i32) -> i32 {{ return base(P {{ a: n }}) + {at} }}\n" for at in range(count)},
                      "main": "".join(f"import w{at}.{{w{at}}}\n" for at in range(count))
                              + "fn main() { print(" + " + ".join(f"w{at}({at})" for at in range(count)) + ") }\n", **changed})


@unittest.skipUnless(sys.platform == "linux", "needs fork on Linux")
class ParallelStoreTests(Workers):
    def test_real_programs_give_the_bytes_of_the_serial_check(self):
        for name in APPLICATIONS:
            entry = ROOT / "applications" / name / "main.crk"
            serial = ScheduledStore(entry)
            expected = answer(serial.check())
            for workers in (1, 2, 4):
                with self.subTest(name, workers=workers):
                    store = self.store(workers, entry)
                    self.assertEqual(answer(store.check()), expected)
                    self.assertEqual(stored(store), stored(serial))
                    self.assertEqual(store.unscheduled, [])
                    self.assertEqual(sorted(step.unit for step in store.steps), list(range(len(store.schedule.units))))
            self.assertEqual(list(differences(store)), [])

    def test_a_module_starts_after_those_below_it_and_checks_overlap(self):
        self.wide()
        # Each check of a w module waits until another one has begun, which only a second worker can do.
        flags, module = self.folder / "flags", ParallelStore.module
        flags.mkdir()
        def meet(store, path):
            if path.stem.startswith("w") and path not in store.done and not store.active:
                (flags / path.stem).touch()
                until = time.monotonic() + 20
                while len(list(flags.iterdir())) < 2:
                    if time.monotonic() > until: raise WholeProgram("nobody else came")
                    time.sleep(0.001)
            return module(store, path)
        store = self.store(3)
        with patch.object(ParallelStore, "module", meet): self.assertIsNone(store.check().whole)
        steps = {step.unit: step for step in store.steps}
        for at, unit in enumerate(store.schedule.units):
            for held in unit.depends: self.assertLessEqual(steps[held].ended, steps[at].began)
        for worker in range(3):
            own = sorted((step.began, step.ended) for step in store.steps if step.worker == worker)
            self.assertTrue(all(first[1] <= second[0] for first, second in zip(own, own[1:])))
        self.assertGreater(len({step.worker for step in store.steps}), 1)

    def test_the_answer_does_not_depend_on_who_is_done_first(self):
        self.wide()
        expected, module = ScheduledStore(self.entry), ParallelStore.module
        wanted = answer(expected.check())
        orders = set()
        for seed in range(6):
            wait = {f"w{at}": random.Random(seed * 10 + at).random() / 50 for at in range(6)}
            def slow(store, path):
                if path not in store.done and not store.active: time.sleep(wait.get(path.stem, 0))
                return module(store, path)
            store = self.store(4)
            with patch.object(ParallelStore, "module", slow): found = store.check()
            self.assertEqual((answer(found), stored(store)), (wanted, stored(expected)))
            orders.add(tuple(step.unit for step in store.steps))
        self.assertGreater(len(orders), 1)

    def test_the_first_fault_of_the_schedule_counts(self):
        # w1 fails at once and w0 late, w3 is fine. A serial check stops at w0.
        fault = "import base.{base}\npub fn %s(n: i32) -> i32 { return %s }\n"
        self.wide(w0=fault % ("w0", "true"), w1=fault % ("w1", "missing"))
        module = ParallelStore.module
        def slow(store, path):
            if path.stem == "w0" and not store.active: time.sleep(0.2)
            return module(store, path)
        serial = ScheduledStore(self.entry)
        expected = serial.check()
        self.assertEqual([d.code for d in expected.diagnostics], [d[0] for d in whole(self.entry)])
        with self.assertRaises(WholeProgram) as reason: ScheduledStore(self.entry).check_modules()
        for workers in (1, 2, 4):
            with self.subTest(workers), patch.object(ParallelStore, "module", slow):
                store = self.store(workers)
                with self.assertRaises(WholeProgram) as found: store.check_modules()
                self.assertEqual(str(found.exception), str(reason.exception))
                self.assertEqual(found.exception.__cause__.diagnostic, reason.exception.__cause__.diagnostic)
                # Nothing that stands after the fault is kept, whoever was done with it.
                self.assertEqual(store.modules.keys(), {path for path in serial.modules})
                again = ScheduledStore(self.entry)
                again.check()
                self.assertEqual(answer(store.check()), answer(again.check()))
        self.wide()
        self.assertEqual(answer(store.check()), answer(serial.check()))

    def test_edits_check_the_same_modules_again(self):
        self.write(deep=DEEP, middle=MIDDLE, main=MAIN)
        serial, stores = ScheduledStore(self.entry), [self.store(workers) for workers in (1, 3)]
        edits = (("", ""), ("return a }", "let r = a return r }"), ("return a }", "return missing }"), ("return a }", "return b }"),
                 ("a: i32, b: i32 }", "a: i32, b: i32, c: i32 }"), ("SIZE: usize = 3", "SIZE: usize = 4"), ("", "// moved\n"))
        for old, new in edits:
            with self.subTest(new):
                self.write(deep=DEEP.replace(old, new, 1))
                expected = answer(serial.check())
                for store in stores:
                    self.assertEqual(answer(store.check()), expected)
                    self.assertEqual(stored(store), stored(serial))
                    if not expected[0]: self.assertEqual(list(differences(store)), [])
        # Without an edit nothing reaches a worker.
        store.check()
        self.assertEqual(store.steps, [])

    def test_a_cycle_starts_no_worker(self):
        self.write(main="import a.{f}\nfn main() { print(f()) }\n", a="import b.{g}\npub fn f() -> i32 { return g() }\n",
                   b="import a.{f}\npub fn g() -> i32 { return f() }\n")
        store = self.store(4)
        with patch.object(module_schedule, "_Pool", side_effect=AssertionError): found = store.check()
        self.assertEqual((found.whole, shown(found.diagnostics)), ("import cycle", whole(self.entry)))
        self.assertEqual([d.code for d in found.diagnostics], ["E201"])
        self.write(b="pub fn g() -> i32 { return 1 }\n")
        self.assertEqual(answer(store.check()), answer(ScheduledStore(self.entry).check()))

    def test_a_lost_worker_and_a_broken_check_are_no_answers(self):
        self.wide()
        module = ParallelStore.module
        def die(store, path):
            if path.stem == "w2" and not store.active: os._exit(7)
            return module(store, path)
        def broken(store, path):
            if path.stem in {"w1", "w3"} and not store.active: raise KeyError(path.stem)
            return module(store, path)
        for workers in (1, 4):
            with self.subTest(workers):
                store = self.store(workers)
                with patch.object(ParallelStore, "module", die), self.assertRaisesRegex(WorkerFailed, "status 7 while it checked w2"): store.check()
                self.assertEqual(multiprocessing.active_children(), [])
                store = self.store(workers)
                with patch.object(ParallelStore, "module", broken), self.assertRaisesRegex(WorkerFailed, "KeyError: 'w1'"): store.check()
                self.assertEqual(multiprocessing.active_children(), [])
                self.assertEqual(answer(store.check())[::2], (None, []))
        with self.assertRaises(ValueError): self.store(0)


def alone():
    """Wait until the kernel no longer lists a thread that has been joined."""
    until = time.monotonic() + 10
    while len(os.listdir("/proc/self/task")) != 1 and time.monotonic() < until: time.sleep(0.001)


@unittest.skipUnless(sys.platform == "linux", "needs fork on Linux")
class LostWorkerTests(Workers):
    """No worker that ends, stops or cannot use its files changes what check_parallel says, or keeps it waiting."""

    def setUp(self):
        super().setUp()
        self.wide()
        self.started = []

    def recovers(self, reason):
        """check_parallel meets this reason, and still says what the ordinary store says."""
        met, check = [], ParallelStore.check
        def watched(store):
            self.started.append(store)
            try: return check(store)
            except Exception as error:
                met.append(f"{type(error).__name__}: {error}")
                raise
        with patch.object(ParallelStore, "check", watched): found = check_parallel(self.entry, 3)
        self.assertEqual(len(met), 1)
        self.assertRegex(met[0], reason)
        self.assertEqual(answer(found), answer(ModuleStore(self.entry).check()))
        self.nothing_left()
        return found

    def nothing_left(self):
        self.assertEqual(multiprocessing.active_children(), [])
        self.assertFalse(any(store.folder.exists() for store in self.started))

    def patched(self, name, action):
        """The method of _Pool, with action(pool) after each call."""
        method = getattr(module_schedule._Pool, name)
        def then(pool, *args):
            method(pool, *args)
            action(pool)
        return patch.object(module_schedule._Pool, name, then)

    def test_a_worker_killed_at_any_time(self):
        def busy(pool):
            if pool.running: pool.processes[min(pool.running)].kill()
        def last(pool):
            if len(pool.checked) == len(pool.units):
                pool.processes[0].kill()
                pool.processes[0].join()
        for action in (busy, last):
            with self.subTest(action.__name__), self.patched("_answer", action): self.recovers("WorkerFailed: Worker . ended with status -9")

    def test_a_fault_is_answered_once_and_a_lost_worker_does_not_hide_it(self):
        self.wide(w1="import base.{base}\npub fn w1(n: i32) -> i32 { return true }\n")
        # Which modules were checked before the fault depends on the order, and the ordinary store has another one.
        expected, wanted = answer(ModuleStore(self.entry).check()), answer(ScheduledStore(self.entry).check())
        self.assertTrue(expected[2])
        self.assertEqual((wanted[0], *wanted[2:]), (expected[0], *expected[2:]))
        with patch.object(module_schedule, "ModuleStore", side_effect=AssertionError): found = check_parallel(self.entry, 3)
        self.assertEqual(answer(found), wanted)
        module = ParallelStore.module
        def die(store, path):
            if path.stem == "w0" and not store.active: os._exit(7)
            return module(store, path)
        with patch.object(ParallelStore, "module", die): self.assertEqual(shown(self.recovers("status 7 while it checked w0").diagnostics), expected[2])

    def test_files_that_cannot_be_used(self):
        def full(store, name, text): raise OSError(28, "No space left on device")
        with patch.object(ParallelStore, "_put", full): self.recovers("WorkerFailed: (?s:.*)No space left")
        def gone(store): raise Miss("gone")
        with patch.object(ParallelStore, "_prune", gone): self.recovers("Miss: gone")
        with patch.object(tempfile, "mkdtemp", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(answer(check_parallel(self.entry, 3)), answer(ModuleStore(self.entry).check()))
        with patch.object(os, "fork", side_effect=BlockingIOError("no processes")): self.recovers("no processes")

    def test_a_worker_that_stops_does_not_keep_the_check_waiting(self):
        def stop(pool):
            for process in pool.processes: os.kill(process.pid, signal.SIGSTOP)
        def flood(pool):
            # More than the channel holds, so the send itself waits for the worker.
            stop(pool)
            pool.news.append(("x" * (8 << 20), None, None))
        def asleep(store): time.sleep(60)
        cases = {"at the start": self.patched("_fork", stop), "during a send": self.patched("_fork", flood),
                 "at the end": patch.object(ParallelStore, "on_exit", asleep)}
        for name, case in cases.items():
            began = time.monotonic()
            with self.subTest(name), case, patch.object(ParallelStore, "_patience", lambda store: 0.5): self.recovers("WorkerFailed: Worker . gave no answer in time")
            self.assertLess(time.monotonic() - began, 20)

    def test_a_worker_that_does_not_end_after_its_last_answer_is_killed(self):
        work = ParallelStore._work
        def linger(store, channel):
            work(store, channel)
            time.sleep(60)
        began = time.monotonic()
        with patch.object(ParallelStore, "_work", linger): self.assertIsNone(self.store(3).check().whole)
        self.assertLess(time.monotonic() - began, 20)
        self.assertEqual(multiprocessing.active_children(), [])

    def test_a_slow_worker_is_not_stuck_while_others_answer(self):
        # Each step has its own time: together these take longer than the limit.
        module = ParallelStore.module
        def slow(store, path):
            if path not in store.done and not store.active: time.sleep(0.5)
            return module(store, path)
        store = self.store(1)
        with patch.object(ParallelStore, "module", slow), patch.object(ParallelStore, "_patience", lambda store: 3): self.assertIsNone(store.check().whole)
        self.assertGreater(sum(step.ended - step.began for step in store.steps), 3)

    def test_the_limit_grows_with_the_program(self):
        store = self.store(2)
        store.sources = {}
        self.assertEqual(store._patience(), 60)
        store.sources = {1: "x" * 500_000, 2: "x" * 500_000}
        self.assertEqual(store._patience(), 160)

    def test_an_interrupt_ends_the_workers_without_a_word_from_them(self):
        script = ("import os, signal, sys, time\nfrom crank_lang.incremental import module_schedule as m\nm._usable_cpus = lambda: 4\n"
                  "send, sent = m._Pool._send, []\n"
                  "def then(pool):\n    send(pool)\n    sent.append(1)\n"
                  "    if len(sent) == 3:\n        print(pool.store.folder, *(p.pid for p in pool.processes), flush=True)\n"
                  # What Ctrl-C does, but the workers get their time to print something.
                  "        for p in pool.processes: os.kill(p.pid, signal.SIGINT)\n        time.sleep(1)\n        os.kill(os.getpid(), signal.SIGINT)\n"
                  "m._Pool._send = then\nm.check_parallel(sys.argv[1], 3)\n")
        done = subprocess.run([sys.executable, "-W", "always", "-c", script, str(self.entry)], cwd=ROOT, start_new_session=True, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, -signal.SIGINT)
        self.assertEqual(done.stderr.count("Traceback"), 1, done.stderr)
        self.assertNotIn("Process ", done.stderr)
        self.assertNotIn("Warning", done.stderr)
        folder, *workers = done.stdout.split()
        self.assertEqual(len(workers), 3)
        self.assertFalse(Path(folder).exists())
        self.assertFalse([worker for worker in workers if Path("/proc", worker).exists()])

    def test_an_interrupt_during_the_fork_waits_until_the_workers_are_known(self):
        context, seen = multiprocessing.get_context("fork").Process, []
        start = context.start
        def interrupted(process):
            start(process)
            seen.append(process)
            os.kill(os.getpid(), signal.SIGINT)
        store = self.store(3)
        with patch.object(context, "start", interrupted), self.assertRaises(KeyboardInterrupt): store.check()
        self.assertEqual(len(seen), 3)
        self.assertEqual(multiprocessing.active_children(), [])
        self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, ()))

    def test_the_folder_goes_without_a_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with ParallelStore(self.entry, 3) as store:
                store.check()
                self.assertTrue(list(store.folder.iterdir()))
            self.assertFalse(store.folder.exists())
            store.close()  # a second time is no fault
            # Something else in its place cannot be removed as a folder, and that changes no answer.
            with ParallelStore(self.entry, 3) as store:
                store.check()
                shutil.rmtree(store.folder)
                store.folder.write_text("")
            store.folder.unlink(missing_ok=True)


@unittest.skipUnless(sys.platform == "linux", "needs fork on Linux")
class NoWorkerTests(Workers):
    def setUp(self):
        super().setUp()
        self.wide()

    def without(self, reason, workers=3):
        """The check starts no process, says why, and has the ordinary answer."""
        store = self.store(workers)
        with patch.object(os, "fork", side_effect=AssertionError): found = store.check()
        self.assertEqual(store.serial_reason, reason)
        self.assertEqual(answer(found), answer(ScheduledStore(self.entry).check()))
        return store

    def test_one_unit(self):
        self.write(main="fn main() { }\n")
        self.without("fewer than two units")

    def test_a_thread(self):
        release = threading.Event()
        other = threading.Thread(target=release.wait)
        other.start()
        try: self.without("the process has other threads")
        finally:
            release.set()
            other.join()
        alone()

    def test_a_thread_that_python_does_not_know(self):
        with patch.object(os, "listdir", lambda path: ["1", "2"]): self.without("the process has other threads")

    def test_another_system(self):
        with patch.object(sys, "platform", "darwin"): self.without("needs fork on Linux")

    def test_children_that_the_kernel_reaps(self):
        before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try: self.without("SIGCHLD is ignored")
        finally: signal.signal(signal.SIGCHLD, before)

    def test_no_more_workers_than_processors(self):
        for cpus, forks in ((3, 3), (2, 2)):
            store, fork, started = self.store(64), os.fork, []
            def counted():
                started.append(1)
                return fork()
            with patch.object(module_schedule, "_usable_cpus", lambda: cpus), patch.object(os, "fork", counted): self.assertIsNone(store.check().whole)
            self.assertEqual((len(started), store.serial_reason), (forks, None))
        for cpus in (0, 1):  # a quota can be below one processor
            with patch.object(module_schedule, "_usable_cpus", lambda: cpus): self.without("needs two CPUs")

    def test_the_quota_of_the_group_counts(self):
        with patch.object(parallel_verify, "cpu_quota", lambda: 1.5), patch.object(module_schedule, "_usable_cpus", parallel_verify._usable_cpus):
            self.without("needs two CPUs")

    def test_a_store_goes_on_with_and_without_workers(self):
        self.write(deep=DEEP, middle=MIDDLE, main=MAIN)
        store, serial = self.store(3), ScheduledStore(self.entry)
        for at, (old, new) in enumerate((("", ""), ("return a }", "let r = a return r }"), ("a: i32, b: i32 }", "a: i32, b: i32, c: i32 }"), ("SIZE: usize = 3", "SIZE: usize = 4"))):
            self.write(deep=DEEP.replace(old, new, 1))
            with patch.object(module_schedule, "_host_unmet", lambda: "chosen" if at % 2 else None): self.assertEqual(answer(store.check()), answer(serial.check()))
            self.assertEqual(store.serial_reason, "chosen" if at % 2 else None)
            self.assertEqual(stored(store), stored(serial))


if __name__ == "__main__":
    unittest.main()
