"""The safety-review generators stay runnable: 20 seeds each, the same text for a seed every time."""
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.review import bounds_programs, harness, redirected_slices, sum_programs

SEEDS = range(20)


class ReviewGeneratorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def test_a_seed_names_one_program(self):
        makers = {"bounds": lambda seed: bounds_programs.prog(random.Random(seed), 3, 2),
                  "sums": lambda seed: sum_programs.prog(random.Random(seed), 3),
                  "slices": lambda seed: redirected_slices.program(seed)[:3]}
        for name, make in makers.items():
            with self.subTest(generator=name):
                first = [make(seed) for seed in SEEDS]
                self.assertEqual(first, [make(seed) for seed in SEEDS])
                self.assertEqual(len(set(map(str, first))), len(SEEDS))

    def test_the_checker_refuses_every_stale_slice_program(self):
        count, _, accepted = redirected_slices.check(SEEDS, 120, self.work, report=lambda *_: None)
        self.assertEqual(count["stale_accepted"], 0)
        self.assertEqual(count["seeds"], len(SEEDS))
        # Without accepted and refused programs the seeds test nothing.
        self.assertTrue(accepted)
        self.assertTrue(count["stale_refused"])

    def test_the_model_gives_the_interpreter_result(self):
        _, _, accepted = redirected_slices.check(SEEDS, 120, self.work, report=lambda *_: None)
        source = redirected_slices.PRE + "".join(redirected_slices.G(seed).source(f"_{seed}") for seed, _ in accepted)
        source += "fn main() {\n" + "\n".join(f"    print(go_{seed}())" for seed, _ in accepted) + "\n}\n"
        path = self.work / "accepted.crk"
        path.write_text(source)
        code, out, err = harness.sh([*harness.CRANK, "run", "--steps", "400000000", path])
        self.assertEqual((code, out.split()[:len(accepted)]), (0, [str(expected) for _, expected in accepted]), err)

    def test_bounds_and_sums_agree_on_direct_wasm(self):
        # Two seeds of small programs: enough to see that tests run, trap and compare.
        for name, program in (("bounds", lambda r: bounds_programs.prog(r, 4, 2)), ("sums", lambda r: sum_programs.prog(r, 4))):
            with self.subTest(generator=name):
                count = harness.compare_backends(program, range(2), 120, ["direct-wasm"], self.work, name,
                                                 report=lambda *_: None)
                self.assertEqual((count["seeds"], count["differences"]), (2, 0))
                self.assertGreater(count["tests"], 0)
                self.assertGreater(count["trapping"], 0)


if __name__ == "__main__":
    unittest.main()
