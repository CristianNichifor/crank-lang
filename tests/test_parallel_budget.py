"""One budget for all parallel engines: how many processes a request gets, and how long a silent worker may take."""
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from fresh_process import FreshProcessCase
from crank_lang.ir import parallel_verify
from crank_lang.support import parallel_budget
from crank_lang.support.parallel_budget import Patience, budget, fork_refusal, in_worker, mark_worker

FORKS = sys.platform == "linux" and hasattr(os, "fork")


def in_child(run):
    """The exit status of run() in a forked child, 99 if it raised."""
    pid = os.fork()
    if pid == 0:
        status = 99
        try: status = run()
        finally: os._exit(status)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


class Case(FreshProcessCase):
    def roomy(self, cpus=6, quota=None):
        for change in (patch.object(os, "sched_getaffinity", return_value=set(range(cpus)), create=True),
                       patch.object(parallel_verify, "cpu_quota", return_value=quota)):
            change.start()
            self.addCleanup(change.stop)


@unittest.skipUnless(FORKS, "Workers are forked on Linux only")
class BudgetTests(Case):
    def test_the_least_of_request_affinity_and_quota_counts(self):
        for cpus, quota, expected in ((6, None, [1, 2, 6, 6]), (6, 3.9, [1, 2, 3, 3]), (2, 8.0, [1, 2, 2, 2]),
                                      (6, 1.9, [1] * 4), (6, 0.5, [1] * 4), (1, None, [1] * 4)):
            with self.subTest(cpus=cpus, quota=quota), \
                 patch.object(os, "sched_getaffinity", return_value=set(range(cpus))), \
                 patch.object(parallel_verify, "cpu_quota", return_value=quota):
                self.assertEqual([budget(wanted) for wanted in (1, 2, 6, 10 ** 12)], expected)

    def test_the_request_is_checked(self):
        for wanted in (0, -1, True, 2.0, "2", None):
            with self.subTest(wanted=wanted), self.assertRaisesRegex(ValueError, "at least 1"): budget(wanted)

    def test_a_worker_has_no_budget_of_its_own(self):
        self.roomy()
        self.assertEqual((budget(4), in_worker()), (4, False))
        def worker():
            mark_worker()
            return budget(4) + 10 * in_worker() + 100 * (fork_refusal() != "worker")
        self.assertEqual(in_child(worker), 11)
        self.assertEqual((budget(4), in_worker()), (4, False))

    def test_the_engines_mark_their_workers(self):
        from pathlib import Path
        from crank_lang.backends.c.parallel_emit import ParallelCBackend
        from crank_lang.frontend.modules import compile_path
        from crank_lang.incremental.parallel_parse import ParallelParse
        self.roomy()
        entry = Path(__file__).resolve().parents[1] / "applications/mini_lang/main.crk"
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        def work(parses, *_): os.write(writer, b"%d" % budget(4))
        with patch.object(ParallelParse, "_work", work), ParallelParse(entry, workers=2, min_bytes=0) as parses:
            for child in parses._children: os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
        self.assertEqual(os.read(reader, 9), b"11")
        emitter = ParallelCBackend(compile_path(entry)[1])
        emitter.min_nodes = 0
        emitter.worker_probe = lambda: os.write(writer, b"%d" % budget(4))
        emitter.generate()
        self.assertEqual(os.read(reader, 9), b"111")
        self.assertEqual(emitter.parallel_report.recovered, 0)

    def test_other_threads_refuse(self):
        self.roomy()
        done = threading.Event()
        thread = threading.Thread(target=done.wait)
        thread.start()
        try: self.assertEqual((fork_refusal(), budget(4)), ("threads", 1))
        finally:
            done.set()
            thread.join()
        with patch.object(os, "listdir", side_effect=OSError): self.assertEqual(budget(4), 1)

    def test_a_native_thread_refuses(self):
        # Python never hears of a thread that a library starts.
        code = """
import ctypes, threading
from crank_lang.ir import parallel_verify
from crank_lang.support import parallel_budget
import os
os.sched_getaffinity = lambda pid: {0, 1}
parallel_verify.cpu_quota = lambda: None
assert parallel_budget.budget(2) == 2
libc = ctypes.CDLL(None)
handle = ctypes.c_ulong()
assert libc.pthread_create(ctypes.byref(handle), None, ctypes.cast(libc.sleep, ctypes.c_void_p), ctypes.c_void_p(30)) == 0
assert threading.active_count() == 1
assert parallel_budget.fork_refusal() == "threads", parallel_budget.fork_refusal()
assert parallel_budget.budget(2) == 1
os._exit(0)
"""
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_ignored_child_signals_refuse(self):
        self.roomy()
        held = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try: self.assertEqual((fork_refusal(), budget(4)), ("SIGCHLD ignored", 1))
        finally: signal.signal(signal.SIGCHLD, held)
        self.assertEqual(budget(4), 4)

    def test_other_platforms_refuse(self):
        self.roomy()
        with patch.object(sys, "platform", "darwin"): self.assertEqual((fork_refusal(), budget(4)), ("platform", 1))


@unittest.skipUnless(FORKS, "Workers are forked on Linux only")
class PatienceTests(Case):
    def child(self, run):
        pid = os.fork()
        if pid == 0:
            try: run()
            finally: os._exit(0)
        def end():
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.addCleanup(end)
        return Patience(pid)

    def waited(self, patience, most):
        started = time.monotonic()
        while (left := patience.left()) and time.monotonic() - started < most: time.sleep(min(left, 0.05))
        return time.monotonic() - started

    def test_only_a_worker_without_cpu_time_is_given_up(self):
        def spin():
            while True: pass
        with patch.object(parallel_budget, "STALL_SECONDS", 0.5):
            self.assertLess(self.waited(self.child(lambda: time.sleep(60)), 20), 10)
            self.assertGreaterEqual(self.waited(self.child(spin), 2), 2)

    def test_a_busy_worker_is_given_up_in_the_end(self):
        def spin():
            while True: pass
        with patch.object(parallel_budget, "STALL_SECONDS", 0.5), patch.object(parallel_budget, "WAIT_SECONDS", 1.0):
            waited = self.waited(self.child(spin), 20)
        self.assertGreaterEqual(waited, 0.9)
        self.assertLess(waited, 10)

    def test_an_answer_starts_both_limits_again(self):
        patience = self.child(lambda: time.sleep(60))
        with patch.object(parallel_budget, "STALL_SECONDS", 0.2), patch.object(parallel_budget, "WAIT_SECONDS", 0.2):
            self.waited(patience, 20)
            self.assertEqual(patience.left(), 0)
            patience.answered()
            self.assertGreater(patience.left(), 0)


if __name__ == "__main__": unittest.main()
