"""The opt-in parallel C emission writes exactly what the ordinary emitter writes."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fresh_process import FreshProcessCase
from crank_lang.backends.c import backend, parallel_emit
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.parallel_emit import MAX_WORKERS, SELECTIONS, ParallelCBackend, split
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.tooling import parallel_budget
from tools.bench.parallel_emit import summarize

ROOT = Path(__file__).resolve().parents[1]
FORKS = sys.platform == "linux" and hasattr(os, "fork")
PROCESSES = range(2, MAX_WORKERS + 1)
# Records in every run, a list only a later one names, generics, errors, cleanup and text.
SOURCE = '''import "base:mem"
type Pair { left: i32, right: i32 }
type Triple { pair: Pair, last: i64 }
error Odd { Value = "odd value" }
fn first(pair: Pair) -> i32 { return pair.left + 1 }
fn same(comptime T: Type, value: T) -> T { return value }
fn halve(n: i32) -> Odd!i32 {
    if n % 2 != 0 { fail Odd.Value }
    return n / 2
}
fn wrap(pair: Pair) -> Triple { return Triple { pair: pair, last: 7 } }
fn fill(count: u64) -> mem.Error!u64 {
    mut heap = system_allocator()
    mut values: Buffer(Triple) = try buffer.reserve(mut heap, 2)
    mut i: u64 = 0
    while i < count {
        try buffer.push(mut values, wrap(Pair { left: 1, right: 2 }))
        i += 1
    }
    return values.len as u64
}
fn main() {
    let table = [3]i64 { 4, 5, 6 }
    print(first(Pair { left: same(i32, 3), right: 4 }), halve(8) catch 0, fill(9) catch 0, table[1])
}
'''


def compiled(path):
    _, checker, diagnostics, _ = compile_path(path)
    if diagnostics: raise ValueError(f"{path}: {diagnostics[0]}")
    return checker


def emitter(kind, checker, *, traps=True, profile="hosted", **settings):
    result = kind(checker, profile=profile)
    if issubclass(kind, ParallelCBackend):
        result.min_nodes = 0
        if kind.workers is None: result.workers = MAX_WORKERS  # whatever CPUs the test machine lends
    for name, value in settings.items(): setattr(result, name, value)
    if traps: result.report_traps()
    return result


def bundle(emitter):
    """Everything a build reads of an emitter after generate(), orders included."""
    source, manifest = emitter.generate()
    return {"source": source, "manifest": manifest, "header": emitter.native_header,
            "modules": list(emitter.native_modules.items()), "entry": emitter.native_entry,
            "units": emitter.unit_names, "types": list(emitter.types.items()), "helpers": emitter.helpers,
            "helper_texts": list(emitter.helper_texts.items()), "layouts": emitter.layout_manifest(),
            "runtime": getattr(emitter, "runtime_headers", None),
            "selections": {name: bool(getattr(emitter, name, False)) for name in (*SELECTIONS, "changes_dirs")}}


class SplitTests(FreshProcessCase):
    def test_boundary_function_goes_to_the_closer_side(self):
        half = (0.5, 0.5)
        self.assertEqual(split([1, 1, 1, 1], half), [2])
        self.assertEqual(split([10, 1, 1], half), [1])
        self.assertEqual(split([1, 1, 10], half), [2])
        self.assertEqual(split([], half), [0])
        self.assertEqual(split([5], half), [0])
        self.assertEqual(split([1, 1], (1.0, 0.0)), [2])

    def test_cuts_ascend_and_may_enclose_empty_runs(self):
        quarters = (0.25,) * 4
        self.assertEqual(split([1] * 8, quarters), [2, 4, 6])
        self.assertEqual(split([1, 100, 1], quarters), [1, 1, 2])
        self.assertEqual(split([1], quarters), [0, 0, 1])


@unittest.skipUnless(FORKS, "The worker needs os.fork on Linux")
class ParallelEmissionTests(FreshProcessCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.path = Path(cls.scratch.name) / "main.crk"
        cls.path.write_text(SOURCE)
        cls.checker = compiled(cls.path)
        # Functions enough for a run in each of four processes.
        cls.application = compiled(ROOT / "applications" / "mini_lang" / "main.crk")

    def setUp(self):
        self.maxDiff = 2000
        self.descriptors = set(os.listdir("/proc/self/fd"))

    def tearDown(self):
        # No worker and no pipe end outlives a request.
        with self.assertRaises(ChildProcessError): os.waitpid(-1, os.WNOHANG)
        self.assertEqual(set(os.listdir("/proc/self/fd")), self.descriptors)

    def assert_same(self, checker, *, forked=True, **settings):
        expected = bundle(emitter(CBackend, checker, **settings))
        parallel = emitter(ParallelCBackend, checker, **settings)
        found = bundle(parallel)
        for name in expected: self.assertEqual(found[name], expected[name], name)
        report = parallel.parallel_report
        if forked:
            self.assertIsNone(report.serial_reason)
            self.assertGreater(report.worker_functions, 0)
            self.assertEqual(report.replayed + report.recovered, report.worker_functions)
        return report

    def test_bundle_is_identical_at_every_process_count(self):
        for workers in PROCESSES:
            for traps in (True, False):
                with self.subTest(workers=workers, traps=traps):
                    report = self.assert_same(self.application, traps=traps, workers=workers)
                    self.assertEqual(report.recovered, 0)
                    self.assertEqual(len(report.workers), workers - 1)

    def test_every_split_is_identical(self):
        for workers in PROCESSES:
            for share in (0.1, 0.2, 0.4, 0.6, 0.8, 0.97):
                with self.subTest(workers=workers, share=share), patch.object(ParallelCBackend, "parent_share", share):
                    self.assertEqual(self.assert_same(self.checker, workers=workers).recovered, 0)

    def test_applications_are_identical(self):
        for name in ("mini_lang", "json_service", "file_pipeline", "search"):
            with self.subTest(application=name):
                self.assertEqual(self.assert_same(compiled(ROOT / "applications" / name / "main.crk")).recovered, 0)

    def test_language_forms_are_identical(self):
        for name in FORMS:
            with self.subTest(program=name):
                self.assert_same(compiled(ROOT / "tests" / "pass" / name))

    def test_emit_c_files_are_identical(self):
        def files(kind):
            with tempfile.TemporaryDirectory() as folder, patch.object(backend, "CBackend", kind):
                output = Path(folder) / "out"
                backend.build(self.checker, output, "native", emit="c")
                return {path.name: path.read_bytes().replace(folder.encode(), b"") for path in output.iterdir()}
        with patch.object(ParallelCBackend, "min_nodes", 0):
            parallel = files(ParallelCBackend)
        self.assertIn("module.c", parallel)
        self.assertEqual(parallel, files(CBackend))

    def test_killed_workers_are_recovered(self):
        def die(): os.kill(os.getpid(), signal.SIGKILL)
        report = self.assert_same_after(die)
        self.assertEqual((report.replayed, report.recovered), (0, report.worker_functions))
        self.assertEqual({os.WTERMSIG(worker.status) for worker in report.workers}, {signal.SIGKILL})

    def test_one_killed_worker_costs_only_its_own_bodies(self):
        parent = os.getpid()
        def die_second():
            # The children are listed in the order of their forks.
            children = Path(f"/proc/{parent}/task/{parent}/children").read_text().split()
            if len(children) > 1 and children[1] == str(os.getpid()): os.kill(os.getpid(), signal.SIGKILL)
        with patch.object(ParallelCBackend, "worker_probe", staticmethod(die_second)), \
                patch.object(parallel_emit._Parent, "receive", self.after_all_ended(parallel_emit._Parent.receive)):
            report = self.assert_same(self.application)
        self.assertEqual([worker.replayed for worker in report.workers],
                         [report.workers[0].functions, 0, report.workers[2].functions])
        self.assertEqual(report.recovered, report.workers[1].functions)

    @staticmethod
    def after_all_ended(receive):
        """No worker may leave the list of children while another reads it."""
        def waiting(parent, run):
            for other in parent.runs: os.waitid(os.P_PID, other.pid, os.WEXITED | os.WNOWAIT)
            return receive(parent, run)
        return waiting

    def test_cut_answer_is_not_read(self):
        real = parallel_emit.pickle.dumps
        for keep in (0, 4, 8, 60):
            def cut(self):
                # What a worker killed in the middle of its answer leaves in the pipe.
                bodies = real(self.bodies)
                os.write(self.descriptor, (parallel_emit.LENGTH.pack(len(bodies)) + bodies)[:keep])
                os._exit(0)
            with self.subTest(keep=keep), patch.object(parallel_emit._Worker, "leave", cut):
                report = self.assert_same(self.checker)
                self.assertEqual((report.replayed, report.recovered), (0, report.worker_functions))

    def test_answers_larger_than_a_pipe_arrive_whole(self):
        checker = compiled(ROOT / "applications" / "kv" / "main.crk")
        report = self.assert_same(checker)
        self.assertEqual(report.recovered, 0)
        self.assertGreater(max(worker.payload_bytes for worker in report.workers), 1 << 16)

    def test_worker_that_raises_or_answers_too_much_is_recovered(self):
        def broken(): raise MemoryError
        def quiet(): parallel_emit.PAYLOAD_LIMIT = 0  # in the worker only
        for probe in (broken, quiet):
            with self.subTest(probe=probe.__name__):
                report = self.assert_same_after(probe)
                self.assertEqual(report.replayed, 0)
                self.assertNotIn(0, [worker.status for worker in report.workers])

    def test_stopped_workers_are_recovered(self):
        def stop(): os.kill(os.getpid(), signal.SIGSTOP)
        started = time.monotonic()
        with patch.object(parallel_budget, "STALL_SECONDS", 0.3): report = self.assert_same_after(stop)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((report.replayed, report.recovered), (0, report.worker_functions))
        self.assertEqual({os.WTERMSIG(worker.status) for worker in report.workers}, {signal.SIGKILL})

    def test_worker_stopped_after_its_answer_does_not_delay_the_end(self):
        parent, leave = os.getpid(), os._exit
        def stop(status):
            if os.getpid() != parent: os.kill(os.getpid(), signal.SIGSTOP)
            leave(status)
        with patch.object(os, "_exit", stop), patch.object(parallel_budget, "STALL_SECONDS", 0.3):
            report = self.assert_same(self.checker)
        self.assertEqual(report.recovered, 0)

    def test_worker_that_never_ends_is_given_up(self):
        def spin():
            while True: pass
        with patch.object(parallel_budget, "WAIT_SECONDS", 0.5): report = self.assert_same_after(spin)
        self.assertEqual(report.replayed, 0)

    def test_slow_worker_is_not_given_up(self):
        def slow():
            end = time.process_time() + 2
            while time.process_time() < end: pass
        with patch.object(parallel_budget, "STALL_SECONDS", 0.5): report = self.assert_same_after(slow)
        self.assertEqual(report.recovered, 0)

    def test_worker_that_waited_for_the_parent_is_not_given_up(self):
        # A full pipe blocks a worker for as long as the parent emits, without any CPU time.
        receive = parallel_emit._Parent.receive
        def late(parent, run):
            run.patience.left()
            time.sleep(1)
            return receive(parent, run)
        checker = compiled(ROOT / "applications" / "kv" / "main.crk")
        with patch.object(parallel_budget, "STALL_SECONDS", 0.3), patch.object(parallel_emit._Parent, "receive", late):
            report = self.assert_same(checker)
        self.assertGreater(max(worker.payload_bytes for worker in report.workers), 1 << 16)
        self.assertEqual(report.recovered, 0)

    def test_answer_in_pieces_is_waited_for(self):
        # Each piece is proof enough: a worker that only writes uses hardly any CPU time.
        real = parallel_emit.pickle.dumps
        def pieces(self):
            answer = real({}) + real(self.bodies)
            answer = parallel_emit.LENGTH.pack(len(answer)) + answer
            for at in range(4):
                time.sleep(0.7)
                os.write(self.descriptor, answer[len(answer) * at // 4:len(answer) * (at + 1) // 4])
            os._exit(0)
        with patch.object(parallel_budget, "STALL_SECONDS", 1.5), patch.object(parallel_emit._Worker, "leave", pieces):
            report = self.assert_same(self.checker, workers=2)
        self.assertEqual(report.recovered, 0)

    def assert_same_after(self, probe):
        with patch.object(ParallelCBackend, "worker_probe", staticmethod(probe)):
            return self.assert_same(self.checker)

    def test_refused_fork_is_recovered(self):
        with patch.object(os, "fork", side_effect=BlockingIOError):
            report = self.assert_same(self.checker, forked=False)
        self.assertEqual(report.serial_reason, "fork failed")

    def test_later_refusal_leaves_the_rest_to_the_parent(self):
        for target, name in ((os, "fork"), (os, "pipe")):
            real, calls = getattr(target, name), []
            def once():
                calls.append(1)
                if len(calls) > 1: raise OSError
                return real()
            with self.subTest(refused=name), patch.object(target, name, once):
                report = self.assert_same(self.checker)
                self.assertEqual((len(report.workers), report.recovered), (1, 0))

    def failing(self, kind, names, workers=None):
        """Emit with a Fault raised by the body of each named function."""
        class Failing(kind):
            def block(self, body, *args, **options):
                for name in names:
                    fn = self.ir.functions[name]
                    if body is fn.children: self.fail(fn, f"no body for {name}")
                return super().block(body, *args, **options)
        target = emitter(kind, self.checker)
        if workers: target.workers = workers
        target.__class__ = Failing
        with self.assertRaises(Fault) as caught: target.generate()
        diagnostic = caught.exception.diagnostic
        return target, (diagnostic.code, diagnostic.message, diagnostic.token)

    def test_fault_in_any_process_is_the_ordinary_diagnostic(self):
        names = list(emitter(CBackend, self.checker).ir.functions)
        middle = names[len(names) // 2]
        for workers in PROCESSES:
            for faults in ((names[0],), (middle,), (names[-1],), (middle, names[-1]), tuple(names)):
                with self.subTest(workers=workers, functions=faults):
                    target, found = self.failing(ParallelCBackend, faults, workers)
                    self.assertEqual(found, self.failing(CBackend, faults)[1])
                    self.assertIsNone(target.parallel_report.serial_reason)
                    self.assertIsNone(target._function_emission_reuse)
                    # Every worker is reaped, asked for its answer or not.
                    self.assertNotIn(None, [worker.status for worker in target.parallel_report.workers])
            target, _ = self.failing(ParallelCBackend, names[-1:], workers)
            # The bodies before the failing one were still used.
            self.assertGreater(target.parallel_report.replayed, 0)
            self.assertEqual(target.parallel_report.recovered, 1)

    def test_ineligible_modes_stay_in_one_process(self):
        with patch.object(os, "fork", side_effect=AssertionError("forked")):
            report = self.assert_same(self.checker, forked=False, debug_lines=True)
            self.assertEqual(report.serial_reason, "debug lines")
            with patch.object(ParallelCBackend, "workers", 1):
                self.assertEqual(self.assert_same(self.checker, forked=False).serial_reason, "one worker")
            with patch.object(os, "sched_getaffinity", return_value={0}):
                alone = ParallelCBackend(self.checker)
                alone.generate()
            self.assertEqual(alone.parallel_report.serial_reason, "one worker")
            small = ParallelCBackend(self.checker)
            small.workers = 2
            small.generate()
            self.assertEqual(small.parallel_report.serial_reason, "small")
            with patch("crank_lang.ir.pass_verify.enabled", return_value=True):
                self.assertEqual(self.assert_same(self.checker, forked=False).serial_reason, "audit")
            done = threading.Event()
            other = threading.Thread(target=done.wait)
            other.start()
            try: report = self.assert_same(self.checker, forked=False)
            finally:
                done.set()
                other.join()
            self.assertEqual(report.serial_reason, "threads")

    def test_worker_count_is_bounded(self):
        for workers in (0, MAX_WORKERS + 1, True, 2.0):
            target = ParallelCBackend(self.checker)
            target.workers = workers
            with self.subTest(workers=workers), self.assertRaisesRegex(ValueError, f"workers must be 1 to {MAX_WORKERS}"):
                target.generate()

    @unittest.skipIf(FORKS and len(os.sched_getaffinity(0)) < 2, "Elapsed time needs a CPU per process")
    def test_benchmark_checks_files_and_times_every_arm(self):
        report = Path(self.scratch.name) / "report.json"
        run = subprocess.run([sys.executable, ROOT / "tools/bench/parallel_emit.py", self.path, "--samples", "1",
                              "--arms", "1", "2", "--min-nodes", "0", "--memory", "--json", report],
                             cwd=ROOT, check=True, capture_output=True, text=True)
        self.assertIn("one worker", run.stdout)
        document = json.loads(report.read_text())
        self.assertEqual(document["limits"]["cpus"], sorted(os.sched_getaffinity(0)))
        result, = document["results"]
        self.assertLessEqual({"module.c", "module.h", "module.d"}, result["digests"].keys())
        self.assertEqual(list(result["summary"]), ["serial", "1", "2"])
        two, = result["samples"]["2"]
        self.assertGreater(two["replayed"], 0)
        self.assertGreater(two["pss"], 0)
        self.assertGreater(two["wall"], two["generate"])
        self.assertGreater(two["steps"]["generate"], two["steps"]["parent_bodies"])

    def test_benchmark_writes_the_files_of_the_command(self):
        # kv holds tests, which a build leaves out.
        source, folder = ROOT / "applications" / "kv" / "main.crk", Path(self.scratch.name)
        subprocess.run([sys.executable, ROOT / "crank", "build", source, "--emit", "c", "-o", folder / "command"],
                       cwd=ROOT, check=True, capture_output=True)
        subprocess.run([sys.executable, ROOT / "tools/bench/parallel_emit.py", "--sample", "4", "--output", folder / "sample",
                        source], cwd=ROOT, check=True, capture_output=True)
        for name in ("module.c", "module.h"):
            self.assertEqual((folder / "sample" / name).read_bytes(), (folder / "command" / name).read_bytes(), name)

    def test_saving_is_paired_by_round(self):
        def record(wall): return dict.fromkeys(("wall", "cpu", "check", "build", "generate", "parent_peak_rss"), wall)
        summary = summarize({"serial": [record(10), record(20), record(40)], "2": [record(8), record(15), record(44)]})
        self.assertAlmostEqual(summary["2"]["saving"], 0.2)
        self.assertEqual([round(value, 6) for value in summary["2"]["saving_range"]], [-0.1, 0.25])
        self.assertEqual(summary["serial"]["saving"], 0)

    def test_ordinary_builds_never_load_the_experiment(self):
        code = ("import sys; from pathlib import Path; from crank_lang.backends.c.backend import CBackend; "
                "from crank_lang.frontend.modules import compile_path; "
                "CBackend(compile_path(Path(sys.argv[1]))[1]).generate(); "
                "assert 'crank_lang.backends.c.parallel_emit' not in sys.modules")
        subprocess.run([sys.executable, "-c", code, str(self.path)], cwd=ROOT, check=True)


# One program per part of the emitter that a body can reach.
FORMS = ("arena-domains.crk", "atomic-orderings.crk", "constant-tables.crk", "drop-exactly-once.crk", "dyn-methods.crk",
         "json-write-float.crk", "random.crk", "simd-int.crk", "small-integers.crk", "task-parallel.crk", "wide-multiply.crk")


if __name__ == "__main__":
    unittest.main()
