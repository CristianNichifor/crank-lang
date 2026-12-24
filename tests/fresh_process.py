"""A test case for code that forks, whatever the tests before it left in the process."""
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
_ALONE = "CRANK_TEST_ALONE"


def _undisturbed():
    """Whether this process has one thread and no children."""
    try: threads = len(os.listdir("/proc/self/task"))
    except OSError: threads = 1
    if not hasattr(os, "waitid"): return threads == 1
    try: os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)  # collects nothing
    except ChildProcessError: return threads == 1
    return False


class FreshProcessCase(unittest.TestCase):
    """Runs a test in a process of its own if this one has other threads or children.

    Native libraries that earlier tests loaded can leave threads behind. The compiler then rightly refuses to
    fork, and what a test does to a worker would happen to the whole test run. A child left behind, such as the
    resource tracker of multiprocessing, looks like a worker that outlived its command."""

    def run(self, result=None):
        if result is None or _undisturbed() or os.environ.get(_ALONE): return super().run(result)
        result.startTest(self)
        try:
            environment = {**os.environ, _ALONE: "1", "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
            try:
                done = subprocess.run([sys.executable, "-m", "unittest", "-v", self.id()], cwd=ROOT, env=environment,
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=300)
                status, output = done.returncode, done.stdout + done.stderr
            except subprocess.TimeoutExpired as late: status, output = "timeout", str(late.stderr or b"", "utf-8", "replace")
            skipped = re.search(r"\.\.\. skipped (.*)", output)
            if status == 0 and skipped: result.addSkip(self, skipped[1])
            elif status == 0 and re.search(r"^Ran 1 test ", output, re.M): result.addSuccess(self)
            else: result.addFailure(self, (AssertionError, AssertionError(f"in its own process: status {status}\n{output}"), None))
        finally: result.stopTest(self)
        return result
