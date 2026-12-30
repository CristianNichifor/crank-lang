"""Offline checks for the grains compared on uneven work. Never build or run here."""
import unittest

from tools.bench import task_scaling as scaling


class BoundedGrainTests(unittest.TestCase):
    def test_bound_caps_the_adaptive_grain_and_never_raises_it(self):
        for count in (1, 16, 17, 511, 512, 513, 65536, 2**32 - 1):
            for threads in scaling.THREADS:
                with self.subTest(count=count, threads=threads):
                    adaptive = scaling.expected_grain("uneven-adaptive", count, threads)
                    bounded = scaling.expected_grain("uneven-bounded", count, threads)
                    self.assertGreaterEqual(bounded, 1)
                    self.assertEqual(bounded, min(adaptive, scaling.MAX_GRAIN))
        self.assertEqual(scaling.expected_grain("uneven-bounded", 512, 1), 128)
        self.assertEqual(scaling.expected_grain("uneven-bounded", 511, 2), 64)

    def test_bound_splits_the_heavy_prefix_that_adaptive_claims_at_once(self):
        count = scaling.CASES["tiny"][0] * 8
        for threads in scaling.THREADS:
            with self.subTest(threads=threads):
                claims = {name: -(-scaling.HEAVY_JOBS // scaling.expected_grain(name, count, threads))
                          for name in scaling.UNEVEN}
                self.assertEqual(claims, {"uneven-fixed": 16, "uneven-adaptive": 1, "uneven-bounded": 8})


if __name__ == "__main__":
    unittest.main()
