"""The audit in two to four processes accepts and rejects what the serial audit does, or leaves the decision to it."""
from copy import deepcopy
import gc
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from fresh_process import FreshProcessCase
from crank_lang.ir import ir_verify, ownership_verify, parallel_verify, pass_verify, place_verify
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.parallel_verify import ParallelDisagreement, serial, shares, verify
from crank_lang.ir.pass_verify import nodes, verification
from tools.checks.conformance import checked

ROOT = Path(__file__).parent
FIXTURES = ("fixtures/guarded-subslices.crk", "fixtures/affine-subslices.crk", "pass/slab-str-elements.crk",
            "pass/view-drop-paths.crk", "pass/range-loops.crk", "pass/task-scope.crk")
GUARDED = FIXTURES[0]
STAGES = ("reuse",), ("reuse", "input")
WORKERS = 2, 3, 4
FORKS = sys.platform == "linux" and hasattr(os, "fork")


def outcome(action):
    try:
        action()
    except Exception as error:
        return type(error), getattr(getattr(error, "diagnostic", None), "message", str(error)), id(getattr(error, "node", None))
    return None


def undeclared(fn):
    node = next(n for n in nodes(fn.children) if n.kind == "name" and "binding" in n.attrs)
    node.attrs["binding"] = "@undeclared"


def reversed_guard(fn):
    next(n for n in nodes(fn.children) if n.kind == "if").children[0].value = ">="


def stale_callee(fn):
    next(n for n in nodes(fn.children) if n.kind == "call").attrs["callee"] = "@stale"


def untyped(fn):
    next(n for n in nodes(fn.children) if "resolved" in n.attrs).attrs.pop("resolved")


def operands_lost(fn):
    next(n for n in nodes(fn.children) if n.kind == "literal").children = None


CHANGES = undeclared, reversed_guard, stale_callee, untyped, operands_lost


class Case(FreshProcessCase):
    @classmethod
    def setUpClass(cls):
        with verification("native"):
            cls.programs = {name: checked(ROOT / name) for name in FIXTURES}

    def setUp(self):
        context = verification("native")
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def in_process(self, chosen, action):
        """Patches that run `action` instead of a replay, but only in this process of the attempt."""
        child, current = parallel_verify._child, [0]

        def tagged(worker, *args):
            current[0] = worker.process
            child(worker, *args)

        def replacing(replay):
            return lambda *args: action(*args) if current[0] == chosen else replay(*args)
        return patch.object(parallel_verify, "_child", tagged), replacing

    def no_child_left(self):
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)

    def falls_back(self, ir, reason, **options):
        """The complete serial audit decided."""
        with patch.object(parallel_verify, "serial", wraps=serial) as audit:
            result = verify(ir, "reuse", "input", **{"force": True, **options})
        self.assertEqual(result.mode, "serial")
        self.assertIn(reason, result.reason)
        audit.assert_called_once_with(ir, "reuse", "input")


class PlanTests(Case):
    def test_the_steps_cover_the_structural_audit(self):
        # On a mismatch review _steps against pass_verify.structural first.
        self.assertEqual(frozenset(pass_verify.structural.__code__.co_names), parallel_verify.STRUCTURAL_NAMES)

    def test_shares_partition_the_functions_and_repeat(self):
        for weights in ([1, 1], [5, 1, 1, 1], [100, 1], list(range(1, 40)), [7] * 23):
            for whole in (0.0, 0.3, 1.0):
                for workers in WORKERS:
                    split = shares(weights, whole, workers)
                    self.assertEqual(len(split), workers)
                    self.assertEqual(sorted(at for share in split for at in share), list(range(len(weights))))
                    self.assertEqual(shares(weights, whole, workers), split)

    def test_the_whole_program_process_gets_fewer_functions(self):
        self.assertEqual([len(share) for share in shares([1] * 12, 0.0, 4)], [3, 3, 3, 3])
        self.assertEqual([len(share) for share in shares([1] * 12, 0.3, 2)], [8, 4])
        self.assertEqual([len(share) for share in shares([1] * 12, 1.0, 4)], [4, 4, 4, 0])

    @unittest.skipUnless(FORKS, "needs fork on Linux")
    def test_shares_that_lose_or_repeat_a_function_are_refused(self):
        def lost(weights, whole=0.0, workers=2):
            return tuple(share - {0} for share in shares(weights, whole, workers))

        def repeated(weights, whole=0.0, workers=2):
            return tuple(share | {0} for share in shares(weights, whole, workers))
        for wrong in (lost, repeated):
            with self.subTest(wrong.__name__), patch.object(parallel_verify, "shares", wrong):
                with self.assertRaisesRegex(AssertionError, "partition"):
                    verify(self.programs[GUARDED], "reuse", workers=3, force=True)

    def test_a_share_limits_iteration_but_not_lookup(self):
        share = parallel_verify._Share({"a": 1, "b": 2, "c": 3}, {0, 2})
        self.assertEqual(list(share.items()), [("a", 1), ("c", 3)])
        self.assertEqual(share["b"], 2)
        self.assertIn("b", share)
        self.assertEqual(set(share.keys()), {"a", "b", "c"})
        self.assertEqual(share.iterated, [[0, 2]])
        next(share.values())  # stopping early leaves no record
        self.assertEqual(share.iterated, [[0, 2]])

    def test_complete_means_every_step_and_function_exactly_once(self):
        steps = [("a", 1, None), ("w", 0, None), ("b", 2, None)]
        ours, theirs = [["a", [[0, 2]]], ["b", [[1], []]]], [["a", [[1]]], ["w", "whole"], ["b", [[0, 2], [0, 1, 2]]]]
        self.assertTrue(parallel_verify._complete(steps, [ours, theirs], 3))
        for count, records in ((4, [ours, theirs]), (3, [ours, theirs[1:]]), (3, [ours, theirs[:1] + theirs[2:]]),
                               (3, [ours + [["w", "whole"]], theirs]), (3, [ours, theirs[:2]]), (3, [ours, ours]),
                               (3, [ours[:1] + [["b", [[1]]]], theirs]), (3, [ours[:1] + [["b", [[1], [2]]]], theirs])):
            self.assertFalse(parallel_verify._complete(steps, [records[0], records[1]], count))

    @unittest.skipUnless(FORKS, "needs fork on Linux")
    def test_whole_program_replays_must_run_somewhere(self):
        run = parallel_verify._Worker.run

        def nowhere(worker, at):
            worker.whole = False
            run(worker, at)

        def everywhere(worker, at):
            worker.whole = True
            run(worker, at)
        for wrong in (nowhere, everywhere):
            for workers in WORKERS:
                with self.subTest(wrong.__name__, workers=workers), patch.object(parallel_verify._Worker, "run", wrong):
                    self.falls_back(self.programs[GUARDED], "exactly once", workers=workers)

    def test_one_worker_or_an_unknown_count(self):
        self.falls_back(self.programs[GUARDED], "one worker requested", workers=1)
        for workers in (0, 5, 2.0, True):
            with self.assertRaises(ValueError):
                verify(self.programs[GUARDED], "reuse", workers=workers)


@unittest.skipUnless(FORKS, "needs fork on Linux")
class ParallelTests(Case):
    def test_valid_programs_are_accepted_in_every_process_count_and_left_unchanged(self):
        for name, ir in self.programs.items():
            before = ir.dump()
            for stages in STAGES:
                for workers in WORKERS:
                    with self.subTest(name, stages=stages, workers=workers):
                        result = verify(ir, *stages, workers=workers, force=True)
                        self.assertEqual((result.mode, result.reason), ("parallel", ""))
                        self.assertEqual(len(result.cpu), workers)
                        for split in result.shares:
                            self.assertEqual(sorted(fn for share in split for fn in share), sorted(ir.functions))
                        self.assertTrue(all(result.shares[0]))
                        self.assertEqual(verify(ir, *stages, workers=workers, force=True).shares, result.shares)
            self.assertEqual(ir.dump(), before)
        self.no_child_left()

    def test_each_corrupted_function_gives_the_serial_error(self):
        rejected, reasons = 0, set()
        for program in self.programs.values():
            for name in list(program.functions)[:12]:
                for change in CHANGES:
                    ir = deepcopy(program)
                    try:
                        change(ir.functions[name])
                    except StopIteration:
                        continue
                    expected = outcome(lambda: serial(ir, "reuse", "input"))
                    for workers in (2, 4):
                        with self.subTest(function=name, change=change.__name__, workers=workers):
                            self.assertEqual(outcome(lambda: verify(ir, "reuse", "input", workers=workers, force=True)), expected)
                    if expected:
                        rejected += 1
                        reasons.add(expected[1].split(":")[-1])
        self.assertGreater(rejected, 40)
        self.assertGreater(len(reasons), 5)
        self.no_child_left()

    def test_the_first_of_two_errors_wins_wherever_each_is_found(self):
        program = self.programs[GUARDED]
        named = [name for name in ("ordered", "across", "split_copy") if name in program.functions]
        orders = set()
        for first in named:
            for second in named:
                if first == second:
                    continue
                for one, two in ((undeclared, undeclared), (reversed_guard, undeclared), (stale_callee, reversed_guard)):
                    ir = deepcopy(program)
                    try:
                        one(ir.functions[first])
                        two(ir.functions[second])
                    except StopIteration:
                        continue
                    expected = outcome(lambda: serial(ir, "reuse", "input"))
                    self.assertIsNotNone(expected)
                    for workers in WORKERS:
                        self.assertEqual(outcome(lambda: verify(ir, "reuse", "input", workers=workers, force=True)), expected)
                    orders.add((first, second, one.__name__))
        self.assertGreaterEqual(len(orders), 4)

    def test_no_later_replay_starts_before_all_structure_is_accepted(self):
        # The process holding the bad function is slow to find it. The other
        # one has nothing to report and must still wait.
        program, caller, structure = self.programs[GUARDED], os.getpid(), ir_verify.verify_ir
        for slow, share in enumerate(verify(program, "reuse", force=True).shares[0]):
            ir = deepcopy(program)
            name = next(n for n in share if any(x.kind == "name" and "binding" in x.attrs for x in nodes(ir.functions[n].children)))
            undeclared(ir.functions[name])

            def delayed(view):
                if (os.getpid() != caller) == bool(slow):
                    time.sleep(0.3)
                return structure(view)

            started = os.pipe()
            self.addCleanup(os.close, started[0])
            with self.subTest(slow=slow), patch.object(ir_verify, "verify_ir", delayed), patch.object(
                    place_verify, "verify_places", lambda *a: os.write(started[1], b"x")):
                with self.assertRaises(IRInvariantError):
                    verify(ir, "reuse", force=True)
                os.close(started[1])
                self.assertEqual(os.read(started[0], 1), b"")

    def test_each_of_four_processes_must_be_complete(self):
        """A lost, stuck, refusing or careless process never lets the program pass on the others' word."""
        ir = self.programs[GUARDED]

        def skip(*args):
            pass

        def reject(*args):
            raise IRInvariantError("only here", next(iter(ir.functions.values())))

        def exhausted(*args):
            raise MemoryError("process")

        for process in range(4):
            cases = [(skip, "exactly once"), (exhausted, "MemoryError")]
            if process:
                cases.append((lambda *args: os._exit(0), "without a report"))
            for owner, name in ((ir_verify, "verify_ir"), (place_verify, "verify_places")):
                for action, reason in cases:
                    child, replacing = self.in_process(process, action)
                    replay = getattr(owner, name)

                    def audit(*args):  # the deciding serial audit is left alone
                        with patch.object(owner, name, replay):
                            return serial(*args)
                    with self.subTest(name, process=process, reason=reason), child, patch.object(
                            owner, name, replacing(replay)), patch.object(parallel_verify, "serial", audit):
                        result = verify(ir, "reuse", workers=4, force=True)
                        self.assertEqual(result.mode, "serial")
                        self.assertIn(reason, result.reason)
                child, replacing = self.in_process(process, reject)
                with self.subTest(name, process=process), child, patch.object(owner, name, replacing(replay)), patch.object(
                        parallel_verify, "serial", skip), self.assertRaisesRegex(ParallelDisagreement, "only here"):
                    verify(ir, "reuse", workers=4, force=True)
        child, replacing = self.in_process(2, lambda *args: time.sleep(30))
        with child, patch.object(ownership_verify, "verify_moves", replacing(ownership_verify.verify_moves)):
            started = time.monotonic()
            self.falls_back(ir, "child", workers=4, timeout=0.5)
            self.assertLess(time.monotonic() - started, 25)
        self.no_child_left()

    def test_children_end_when_the_caller_dies(self):
        script = ("import os, signal, sys\nfrom crank_lang.ir import ir_verify\nfrom tools.checks.conformance import checked\n"
                  "from crank_lang.ir.parallel_verify import verify\nfrom crank_lang.ir.pass_verify import verification\n"
                  "with verification('native'):\n    ir = checked(sys.argv[1])\n    caller = os.getpid()\n"
                  "    replay = ir_verify.verify_ir\n"
                  "    ir_verify.verify_ir = lambda ir: replay(ir) if os.getpid() != caller else os.kill(caller, signal.SIGKILL)\n"
                  "    verify(ir, 'reuse', workers=4, force=True, timeout=300)\n")
        # Returns only when no process holds the output pipes any more.
        done = subprocess.run([sys.executable, "-c", script, str(ROOT / GUARDED)], cwd=ROOT.parent,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (-signal.SIGKILL, ""))

    def test_memory_and_cpus_limit_the_processes(self):
        ir = self.programs[GUARDED]
        resident = parallel_verify._kib("/proc/self/status", "VmRSS:")
        for room, processes in ((3.5, 3), (2.5, 2)):
            with patch.object(parallel_verify, "memory_room", lambda: int(room * resident)):
                self.assertEqual(len(verify(ir, "reuse", workers=4, force=True).cpu), processes)
        for failing in (lambda: resident, unittest.mock.Mock(side_effect=OSError)):
            with patch.object(parallel_verify, "memory_room", failing):
                self.falls_back(ir, "too little free memory", workers=4)
        with patch.object(parallel_verify, "MINIMUM_STATEMENTS", 0), patch.object(parallel_verify, "cpu_quota", lambda: 3.5), \
                patch.object(os, "sched_getaffinity", lambda pid: set(range(8))):
            self.assertEqual(len(verify(ir, "reuse", workers=4).cpu), 3)

    def test_a_group_memory_limit_counts(self):
        files = {"/proc/self/cgroup": "0::/a/b\n", "/sys/fs/cgroup/a/b/memory.max": "max\n",
                 "/sys/fs/cgroup/a/memory.max": "8192000\n", "/sys/fs/cgroup/a/memory.current": "4096000\n",
                 "/sys/fs/cgroup/a/memory.stat": "anon 1\ninactive_file 1024000\n", "/proc/meminfo": "MemAvailable: 9000 kB\n"}

        def opened(path, **options):
            if path not in files:
                raise FileNotFoundError(path)
            return io.StringIO(files[path])
        with patch.object(parallel_verify, "open", opened, create=True):
            self.assertEqual(parallel_verify.memory_room(), 5000)
            files["/proc/meminfo"] = "MemAvailable: 10 kB\n"
            self.assertEqual(parallel_verify.memory_room(), 10)

    def test_a_replay_that_skips_functions_is_not_accepted(self):
        replay = place_verify.verify_places
        caller = os.getpid()

        def none(ir, stage, bodies=None):
            pass

        def early(ir, stage, bodies=None):
            next(iter(ir.functions.items()), None)

        def twice(ir, stage, bodies=None):
            replay(ir, stage, bodies)
            replay(ir, stage, bodies)

        for wrong in (none, early, twice):
            for process in ("caller", "child"):
                def chosen(*args):
                    return (wrong if (os.getpid() == caller) == (process == "caller") else replay)(*args)
                with self.subTest(wrong.__name__, process=process), patch.object(place_verify, "verify_places", chosen):
                    self.falls_back(self.programs[GUARDED], "exactly once")

    def test_a_lost_or_stuck_child_leaves_the_decision_to_the_serial_audit(self):
        replay, caller = ownership_verify.verify_moves, os.getpid()

        def in_child(action):
            return lambda *args: action() if os.getpid() != caller else replay(*args)

        def killed():  # not os.abort: a crash handler may hold the child for seconds
            os.kill(os.getpid(), signal.SIGKILL)

        def exhausted():
            raise MemoryError("child")

        for action, reason, timeout in ((lambda: os._exit(0), "without a report", 60), (killed, "without a report", 60),
                                        (exhausted, "MemoryError", 60), (lambda: time.sleep(30), "child", 0.5)):
            with self.subTest(reason), patch.object(ownership_verify, "verify_moves", in_child(action)):
                started = time.monotonic()
                self.falls_back(self.programs[GUARDED], reason, timeout=timeout)
                self.assertLess(time.monotonic() - started, 25)
        self.no_child_left()

        broken = deepcopy(self.programs[GUARDED])
        reversed_guard(broken.functions["ordered"])
        with patch.object(ownership_verify, "verify_moves", in_child(lambda: os._exit(0))):
            self.assertEqual(outcome(lambda: verify(broken, "reuse", "input", force=True)),
                             outcome(lambda: serial(broken, "reuse", "input")))

    def test_a_child_that_stops_after_its_report_is_not_waited_for(self):
        ir, leave, fork, children = self.programs[GUARDED], os._exit, os.fork, []

        def stop(status):
            os.kill(os.getpid(), signal.SIGSTOP)
            leave(status)

        def forked():
            children.append(fork())
            return children[-1]

        def waited(*args):
            for child in children:
                os.kill(child, signal.SIGKILL)
            raise AssertionError("still waiting for a stopped child")

        before = signal.signal(signal.SIGALRM, waited)
        self.addCleanup(signal.signal, signal.SIGALRM, before)
        self.addCleanup(signal.alarm, 0)
        for workers in WORKERS:
            children.clear()
            signal.alarm(30)
            with self.subTest(workers), patch.object(os, "_exit", stop), patch.object(os, "fork", forked), patch.object(
                    parallel_verify, "_report", wraps=parallel_verify._report) as report:
                self.falls_back(ir, "the child did not finish in time", workers=workers, timeout=3)
                # The complete report of the first child was there, and was not enough.
                self.assertEqual(report.call_count, 1)
            signal.alarm(0)
            self.no_child_left()

    def test_nothing_may_follow_a_report(self):
        for data, reason in ((b"{}\n", None), (b"{}\n{", "unexpected report"), (b"{}", "without a report")):
            source, sink = os.pipe()
            self.addCleanup(os.close, source)
            os.write(sink, data)
            os.close(sink)
            reports = parallel_verify._Reports(source, time.monotonic() + 10)
            with self.subTest(data):
                if reason is None:
                    self.assertEqual(reports.line(), b"{}")
                    reports.end()
                else:
                    with self.assertRaisesRegex(parallel_verify._Unavailable, reason):
                        reports.line()
                        reports.end()

    def test_a_rejection_the_serial_audit_does_not_repeat_is_an_error(self):
        replay, caller = place_verify.verify_places, os.getpid()
        for process in ("caller", "child"):
            seen = []

            def reject(ir, stage, bodies=None):
                here = "caller" if os.getpid() == caller else "child"
                if here == process and not seen and type(ir.functions) is not dict:
                    seen.append(here)
                    raise IRInvariantError("only here", next(iter(self.programs[GUARDED].functions.values())))
                return replay(ir, stage, bodies)
            with self.subTest(process), patch.object(place_verify, "verify_places", reject):
                with self.assertRaisesRegex(ParallelDisagreement, "only here"):
                    verify(self.programs[GUARDED], "reuse", force=True)
        self.no_child_left()

    def test_unmet_prerequisites_run_the_serial_audit(self):
        ir = self.programs[GUARDED]
        self.falls_back(ir, "too little work", force=False)
        with patch.object(parallel_verify, "MINIMUM_STATEMENTS", 0), patch.object(parallel_verify, "cpu_quota", lambda: 1.0):
            self.falls_back(ir, "needs two CPUs", force=False)
        with patch.object(parallel_verify, "MINIMUM_STATEMENTS", 0), patch.object(parallel_verify, "cpu_quota", lambda: None), \
                patch.object(os, "sched_getaffinity", lambda pid: {0, 1}):
            self.assertEqual(verify(ir, "reuse").mode, "parallel")
        with patch.object(parallel_verify, "_kib", lambda path, key: 1):
            self.falls_back(ir, "too little free memory")
        with patch.object(parallel_verify, "STRUCTURAL_NAMES", frozenset()):
            self.falls_back(ir, "structural audit has changed")
        with patch.object(os, "fork", side_effect=BlockingIOError("no processes")):
            self.falls_back(ir, "no processes")
        provided = deepcopy(ir)
        provided.native_providers["x"] = None
        self.assertIn("native providers", parallel_verify._program_unmet(provided))
        release = threading.Event()
        other = threading.Thread(target=release.wait)
        other.start()
        try:
            self.falls_back(ir, "other threads")
        finally:
            release.set()
            other.join()
        # The kernel lists a joined thread a little longer, and the next test needs a process without one.
        until = time.monotonic() + 10
        while len(os.listdir("/proc/self/task")) != 1 and time.monotonic() < until:
            time.sleep(0.001)
        with patch.object(os, "listdir", side_effect=FileNotFoundError("/proc")):
            self.falls_back(ir, "cannot be counted")

    def test_children_that_the_kernel_reaps(self):
        """With SIGCHLD ignored, which a program inherits, nobody can wait for a child."""
        ir, broken = self.programs[GUARDED], deepcopy(self.programs[GUARDED])
        undeclared(broken.functions["ordered"])
        before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            with patch.object(os, "fork", side_effect=AssertionError):
                self.falls_back(ir, "SIGCHLD is ignored", workers=4)
            child = os.fork()
            if not child:
                os._exit(0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(child, 0)  # returns once the child is gone
            self.assertIsNone(parallel_verify._reap(child, kill=True))
            # If it is ignored only after the question was asked, the serial audit still decides.
            with patch.object(parallel_verify, "_host_unmet", lambda: None):
                for workers in WORKERS:
                    self.falls_back(ir, "the child ended with status None", workers=workers)
                    self.assertEqual(outcome(lambda: verify(broken, "reuse", "input", workers=workers, force=True)),
                                     outcome(lambda: serial(broken, "reuse", "input")))
        finally:
            signal.signal(signal.SIGCHLD, before)
        self.assertEqual(verify(ir, "reuse", force=True).mode, "parallel")

    def test_without_the_audit_only_the_ordinary_checks_run(self):
        token = pass_verify._target.set(None)
        try:
            with patch.object(ir_verify, "verify_ir", wraps=ir_verify.verify_ir) as structure:
                self.assertEqual(verify(self.programs[GUARDED], "reuse", force=True).reason, "verification is not enabled")
            structure.assert_called_once_with(self.programs[GUARDED])
        finally:
            pass_verify._target.reset(token)

    def test_descriptors_and_collection_are_restored(self):
        broken = deepcopy(self.programs[GUARDED])
        undeclared(broken.functions["ordered"])
        for enabled, workers in ((True, 2), (False, 4)):
            (gc.enable if enabled else gc.disable)()
            try:
                before = os.listdir("/proc/self/fd")
                verify(self.programs[GUARDED], "reuse", workers=workers, force=True)
                outcome(lambda: verify(broken, "reuse", workers=workers, force=True))
                self.assertEqual(os.listdir("/proc/self/fd"), before)
                self.assertEqual(gc.isenabled(), enabled)
            finally:
                gc.enable()

    def test_buffered_output_is_written_once(self):
        script = ("import sys\nfrom tools.checks.conformance import checked\n"
                  "from crank_lang.ir.parallel_verify import verify\nfrom crank_lang.ir.pass_verify import verification\n"
                  "with verification('native'):\n    ir = checked(sys.argv[1])\n    sys.stdout.write('once ')\n"
                  "    sys.stdout.write(verify(ir, 'reuse', force=True).mode)\n")
        done = subprocess.run([sys.executable, "-c", script, str(ROOT / GUARDED)], cwd=ROOT.parent,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout, done.stderr), ("once parallel", ""))


class ControlGroupTests(FreshProcessCase):
    def test_the_tightest_control_group_counts(self):
        files = {"/proc/self/cgroup": "0::/a/b\n", "/sys/fs/cgroup/a/cpu.max": "150000 100000\n",
                 "/sys/fs/cgroup/a/b/cpu.max": "max 100000\n"}
        def read(path, **_):
            if path not in files: raise FileNotFoundError(path)
            return io.StringIO(files[path])
        with patch.object(parallel_verify, "open", read, create=True):
            self.assertEqual(parallel_verify.cpu_quota(), 1.5)
            files["/sys/fs/cgroup/a/b/cpu.max"] = "50000 100000\n"
            self.assertEqual(parallel_verify.cpu_quota(), 0.5)
            files["/proc/self/cgroup"] = "4:cpu:/a\n"
            self.assertIsNone(parallel_verify.cpu_quota())
            del files["/proc/self/cgroup"]
            self.assertIsNone(parallel_verify.cpu_quota())


class NestingTests(FreshProcessCase):
    @unittest.skipUnless(FORKS, "needs fork on Linux")
    def test_no_engine_starts_workers_inside_a_worker(self):
        from crank_lang.incremental.parallel_parse import usable_workers
        from crank_lang.tooling import parallel_budget
        with patch.object(parallel_budget, "_in_worker", True):
            self.assertEqual(parallel_verify._host_unmet(), "already in a worker process")
            self.assertEqual((parallel_budget.budget(4), usable_workers(4)), (1, 0))


if __name__ == "__main__":
    unittest.main()
