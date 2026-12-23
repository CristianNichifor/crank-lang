"""FreshProcessCase must report what a test did in the process of its own."""
import os
import threading
import unittest

from fresh_process import FreshProcessCase


class Samples:  # not a test case, so discovery does not run these
    class Case(FreshProcessCase):
        def id(self): return f"{__name__}.Samples.Case.{self._testMethodName}"

        def passes(self): self.assertEqual(len(os.listdir("/proc/self/task")), 1)

        def fails(self): self.assertEqual("expected", "found")

        def skips(self): self.skipTest("no such thing")

        def ends(self): os._exit(7)


@unittest.skipUnless(os.path.isdir("/proc/self/task"), "Linux lists the threads of a process")
class FreshProcessTests(unittest.TestCase):
    def outcome(self, name):
        result, done = unittest.TestResult(), threading.Event()
        thread = threading.Thread(target=done.wait)
        thread.start()
        try: Samples.Case(name).run(result)
        finally:
            done.set()
            thread.join()
        self.assertEqual(result.testsRun, 1)
        return [text for _, text in result.failures + result.errors], [reason for _, reason in result.skipped]

    def test_each_outcome_is_passed_on(self):
        self.assertEqual(self.outcome("passes"), ([], []))
        self.assertEqual(self.outcome("skips"), ([], ["'no such thing'"]))
        for name, text in (("fails", "'expected' != 'found'"), ("ends", "status 7")):
            with self.subTest(name=name):
                failures, skipped = self.outcome(name)
                self.assertEqual((len(failures), skipped), (1, []))
                self.assertIn(text, failures[0])


if __name__ == "__main__": unittest.main()
