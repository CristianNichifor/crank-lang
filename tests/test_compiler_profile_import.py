"""The compiler profile hooks, which every crank invocation imports, load no threading module."""
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from crank_lang.support import compiler_profile

ROOT = Path(__file__).resolve().parent.parent


class ColdProfileImport(unittest.TestCase):
    def test_import_leaves_threading_unloaded(self):
        code = ("import sys\n"
                "before = 'threading' in sys.modules\n"
                "from crank_lang.support.compiler_profile import install_from_environment, phase\n"
                "with phase('compiler invocation'): pass\n"
                "print(before, 'threading' in sys.modules)\n")
        done = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual(done.returncode, 0, done.stderr)
        before, after = done.stdout.split()
        if before == "True": self.skipTest("this interpreter loads threading at startup")
        self.assertEqual(after, "False")

    def test_recorder_storage_is_the_threading_local_type(self):
        self.assertIsInstance(compiler_profile._local, threading.local)

    def test_recorder_stays_local_to_its_thread(self):
        seen = []
        with compiler_profile.CompilerProfiler() as profiler:
            self.assertIs(compiler_profile.active(), profiler)
            worker = threading.Thread(target=lambda: seen.append(
                (compiler_profile.active(), compiler_profile.phase("other thread"))))
            worker.start()
            worker.join()
            with compiler_profile.phase("recorded"): pass
        self.assertEqual(seen, [(None, compiler_profile._inactive)])
        self.assertEqual([event["phase"] for event in profiler.events], ["recorded"])
        self.assertIsNone(compiler_profile.active())


if __name__ == "__main__":
    unittest.main()
