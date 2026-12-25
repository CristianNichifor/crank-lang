"""applications/table_store after a batch that was killed or failed: the batches that follow it find a sound file."""
import copy
from pathlib import Path
import random
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stop_at_write import build_stopper, stopping  # noqa: E402
from table_store_cases import PROGRAM, Store, oracle  # noqa: E402

MEMORY = 1 << 20  # of --memory 1


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "needs clang and LD_PRELOAD")
class TableStoreStoppedTests(Store, unittest.TestCase):
    WAYS = ("native",)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stopper = build_stopper(cls.folder)

    def changes(self, chance, count, order):
        """Puts and some deletes with keys of one range, so that a batch meets the pages of the one before."""
        keys = [b"k%05d" % chance.randrange(9000) for _ in range(count)]
        if order == "sorted": keys.sort()
        return [("delete", b"t", key) if chance.random() < 0.05 else ("put", b"t", key, chance.randbytes(chance.randrange(20, 300)).hex().encode())
                for key in keys]

    def stopped(self, stop, given=b"", command="batch"):
        return subprocess.run([self.folder / "native" / PROGRAM, "--memory", "1", "t.db", command], cwd=self.root, input=given, capture_output=True,
                              env=stopping(self.stopper, stop), timeout=300)

    def assert_holds(self, model, label):
        self.assertTrue(self.right("dump") == oracle.dump(model), (label, "the table is another one"))
        self.right("check")

    def follow(self, order, ways):
        chance = random.Random(order)
        base = {}
        # Few pages: a large tree would push the pages of the stopped batch out of the memory, and hide that they are old.
        self.batch(base, self.changes(chance, 40, "shuffled"))
        start = self.file.read_bytes()
        # The first is larger than the memory more than twice, and so is one of those that follow.
        victim, *later = (self.changes(chance, count, order) for count in (9000, 7000, 300))
        for large in (victim, later[0]): self.assertGreater(len(oracle.lines(large)), 2 * MEMORY)
        done = copy.deepcopy(base)
        for change in victim: oracle.apply(done, *change)
        victim = oracle.lines(victim)
        calls = self.stopped("count:1", victim).stderr.count(b"call\n")
        self.assertGreater(calls, 10)
        for how in ways:
            for number in range(1, calls + 1):
                label = (order, how, number)
                self.file.write_bytes(start)
                run = self.stopped(f"{how}:{number}", victim)
                lock = self.root / "t.db.lock"
                if how in ("error", "full", "broken"):
                    # A full disk does not stop a sync.
                    self.assertIn(run.returncode, (0, 2) if how == "full" else (2,), label)
                    self.assertFalse(lock.exists(), label)
                    unknown = b"may be in the file or not" in run.stderr
                    self.assertTrue(how == "broken" or not unknown, (label, run.stderr))
                    model = done if run.returncode == 0 or unknown and self.right("dump") == oracle.dump(done) else base
                else:
                    self.assertEqual(run.returncode, -9, label)
                    lock.unlink()
                    model = done if self.right("dump") == oracle.dump(done) else base
                self.assert_holds(model, label)
                model = copy.deepcopy(model)
                # The small one is first every other time: it changes what the large one finds.
                for changes in later[::1 if number % 2 else -1]:
                    self.batch(model, changes, options=("--memory", "1"))
                    self.assert_holds(model, label)

    def test_sorted_batches_after_a_killed_one(self): self.follow("sorted", ("before", "after", "half"))
    def test_shuffled_batches_after_a_killed_one(self): self.follow("shuffled", ("before", "after", "half"))
    def test_batches_after_one_that_failed(self): self.follow("shuffled", ("error", "full", "broken"))

    def test_a_compact_that_is_stopped(self):
        model = {}
        self.batch(model, self.changes(random.Random(1), 4000, "shuffled"), options=("--memory", "1"))
        start = self.file.read_bytes()
        calls = self.stopped("count:1", command="compact").stderr.count(b"call\n")
        self.assertGreater(calls, 5)
        for how in ("before", "after", "half", "error", "full", "broken"):
            for number in range(1, calls + 1):
                label = (how, number)
                self.file.write_bytes(start)
                run = self.stopped(f"{how}:{number}", command="compact")
                if run.returncode == -9: (self.root / "t.db.lock").unlink()
                else: self.assertEqual([path.name for path in self.root.iterdir()], ["t.db"], (label, run.stderr))
                self.assert_holds(model, label)
                self.right("compact")
                self.assertEqual([path.name for path in self.root.iterdir()], ["t.db"], label)
                self.assert_holds(model, label)


if __name__ == "__main__":
    unittest.main()
