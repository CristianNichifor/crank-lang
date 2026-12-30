"""Offline checks for the opt-in comparison of expensive job placement. Never build or run here."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import task_scaling as scaling


JOBS = scaling.CASES["tiny"][0] * 8
MEDIANS = {"uneven-fixed": 4000, "uneven-adaptive": 8000, "uneven-bounded": 2000,
           "spread-fixed": 2000, "spread-adaptive": 2000, "spread-bounded": 4000}
HOST = {"cpu_model": "synthetic", "available_cpus": 4, "logical_cpus": 8}


def placement_cases():
    cases = {}
    for name, duration in MEDIANS.items():
        spread = name in scaling.SPREAD
        rows = [{"executor": "parallel" if n else "sequential", "threads": n, "median_ns": duration,
                 "ns_per_scope": duration, "speedup_vs_one": 1, "grain": scaling.expected_grain(name, JOBS, n)}
                for n in scaling.THREADS]
        cases[name] = {"placement": "spread" if spread else "prefix", "scopes": 1, "tasks_per_scope": 8,
                       "jobs": JOBS, "heavy_jobs": 1024, "total_rounds": scaling.uneven_total(JOBS),
                       "pool_eligible_sites": 7, "verified_sum": 43 if spread else 42, "rows": rows}
    return cases


class PlacementTests(unittest.TestCase):
    def test_spread_work_keeps_the_jobs_and_rounds_of_the_prefix(self):
        self.assertEqual(scaling.spread_stride(JOBS), 64)
        with patch.object(scaling, "HEAVY_JOBS", 2), patch.object(scaling, "HEAVY_ROUNDS", 3):
            self.assertEqual(scaling.spread_stride(8), 4)
            self.assertEqual(scaling.spread_reference(8), scaling.checksum(
                [(1, 3), (2, 1), (3, 1), (4, 1), (5, 3), (6, 1), (7, 1), (8, 1)]))
            self.assertEqual(scaling.uneven_reference(8), scaling.checksum(
                [(1, 3), (2, 3), (3, 1), (4, 1), (5, 1), (6, 1), (7, 1), (8, 1)]))
            self.assertNotEqual(scaling.spread_reference(8), scaling.uneven_reference(8))
            with self.assertRaisesRegex(ValueError, "cannot space"):
                scaling.spread_stride(7)
        for grain in (64, 128, 2048, 16_384):
            claims = -(-JOBS // grain)
            with self.subTest(grain=grain):
                # Every spread claim holds the same rounds, so the largest times the count is the total.
                self.assertEqual(scaling.largest_claim(True, grain, JOBS) * claims, scaling.uneven_total(JOBS))
                self.assertEqual(scaling.heavy_claims(True, grain, JOBS), claims)
                self.assertEqual(scaling.largest_claim(False, grain, JOBS), scaling.uneven_total(grain))
        self.assertEqual(scaling.heavy_claims(True, 16, JOBS), 1024)
        self.assertEqual(scaling.largest_claim(True, 16, JOBS), 256 + 15)

    def test_spread_cases_exist_only_in_the_placement_program(self):
        default = scaling.program(4)
        placed = scaling.program(4, placement=True)
        self.assertNotIn("spread", default)
        for selector in scaling.SPREAD.values():
            self.assertNotIn(f"'{selector}' {{", default)
        self.assertLessEqual(set(default.splitlines()), set(placed.splitlines()))
        self.assertIn("    if index % 64 == 0 { return 256 }", placed)
        self.assertNotIn("STRIDE", placed)
        self.assertNotIn("ROUNDS", placed)
        self.assertEqual(placed.count("spawn tasks, drain_spread(ref jobs)"), 8)
        self.assertLess(placed.index("fn shared_spread("), placed.index("fn main("))
        for selector, plan in (("x", "work.batch(65536, 64)"), ("y", "work.adaptive_batch(65536, 4)"),
                               ("z", "work.bounded_batch(65536, 4, 128)")):
            arm = placed[placed.index(f"'{selector}' {{"):]
            self.assertIn(f"let jobs = try {plan}", arm[:arm.index("        }")])
            self.assertIn("print(try shared_spread(executor, ref jobs))", arm[:arm.index("        }")])
        self.assertIn("task.sequential()", scaling.program(None, placement=True))
        self.assertEqual(len(set((scaling.SHARED | scaling.UNEVEN | scaling.SPREAD).values())), 8)

    def test_placements_are_compared_per_policy_and_executor(self):
        cases = placement_cases()
        before = copy.deepcopy(cases)
        placed = scaling.placement_comparison(cases)
        self.assertEqual(cases, before)
        self.assertEqual(json.loads(json.dumps(placed)), placed)
        self.assertEqual(placed["cases"]["bounded"], {"prefix": "uneven-bounded", "spread": "spread-bounded"})
        self.assertEqual((placed["jobs"], placed["total_rounds"], placed["scopes"], placed["participants"]),
                         (65536, 326_656, 1, 8))
        self.assertEqual((placed["heavy_jobs"], placed["heavy_rounds"], placed["stride"]), (1024, 256, 64))
        self.assertEqual((placed["fixed_grain"], placed["max_grain"]), (64, 128))
        self.assertEqual(placed["verified_sum"], {"prefix": 42, "spread": 43})
        self.assertEqual(placed["pool_eligible_sites"], {"prefix": 7, "spread": 7})
        self.assertEqual([(row["executor"], row["threads"]) for row in placed["rows"]],
                         [("sequential", None), ("parallel", 1), ("parallel", 2), ("parallel", 4), ("parallel", 8)])
        for row in placed["rows"]:
            self.assertEqual(list(row["policies"]), ["fixed", "adaptive", "bounded"])
            self.assertEqual(row["lowest_median"], {"prefix": "bounded", "spread": "fixed"})

        one = placed["rows"][1]["policies"]
        self.assertEqual({policy: (v["grain"], v["claims"]) for policy, v in one.items()},
                         {"fixed": (64, 1024), "adaptive": (16_384, 4), "bounded": (128, 512)})
        self.assertEqual({policy: (v["prefix"]["heavy_claims"], v["prefix"]["largest_claim_rounds"])
                          for policy, v in one.items()},
                         {"fixed": (16, 16_384), "adaptive": (1, 277_504), "bounded": (8, 32_768)})
        self.assertEqual({policy: (v["spread"]["heavy_claims"], v["spread"]["largest_claim_rounds"])
                          for policy, v in one.items()},
                         {"fixed": (1024, 319), "adaptive": (4, 81_664), "bounded": (512, 638)})
        self.assertEqual({policy: v["spread_speedup"] for policy, v in one.items()},
                         {"fixed": 2, "adaptive": 4, "bounded": .5})
        adaptive = one["adaptive"]["spread"]
        self.assertEqual((adaptive["median_ns"], adaptive["ns_per_scope"], adaptive["speedup_vs_one"]),
                         (2000, 2000, 1))
        self.assertEqual(adaptive["ns_per_round"], 2000 / 326_656)
        self.assertEqual(adaptive["largest_claim_share"], .25)
        eight = placed["rows"][4]["policies"]["adaptive"]
        self.assertEqual((eight["grain"], eight["claims"], eight["spread"]["largest_claim_rounds"]),
                         (2048, 32, 10_208))

    def test_unmatched_cases_fail_closed(self):
        for field in ("jobs", "total_rounds", "heavy_jobs", "scopes", "tasks_per_scope"):
            cases = placement_cases()
            cases["spread-adaptive"][field] = 0
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f"differs in {field}$"):
                scaling.placement_comparison(cases)
        for field in ("verified_sum", "pool_eligible_sites"):
            cases = placement_cases()
            cases["spread-bounded"][field] = 0
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f"differs in {field} for spread"):
                scaling.placement_comparison(cases)
        cases = placement_cases()
        for name in scaling.SPREAD:
            cases[name]["verified_sum"] = 42
        with self.assertRaisesRegex(ValueError, "one sum for both placements"):
            scaling.placement_comparison(cases)
        cases = placement_cases()
        cases["spread-fixed"]["placement"] = "prefix"
        with self.assertRaisesRegex(ValueError, "expected spread cases"):
            scaling.placement_comparison(cases)
        cases = placement_cases()
        cases["spread-fixed"]["rows"].reverse()
        with self.assertRaisesRegex(ValueError, "differs in threads"):
            scaling.placement_comparison(cases)
        cases = placement_cases()
        cases["spread-adaptive"]["rows"][2]["grain"] = 64
        with self.assertRaisesRegex(ValueError, "differs in grain for adaptive"):
            scaling.placement_comparison(cases)
        cases = placement_cases()
        del cases["spread-bounded"]
        with self.assertRaises(KeyError):
            scaling.placement_comparison(cases)

    def test_summary_lists_both_placements(self):
        text = scaling.placement_summary({"runner": HOST, "placement": scaling.placement_comparison(placement_cases())})
        self.assertIn("## Native task scaling, expensive job placement", text)
        self.assertIn("Both placements run 65,536 jobs and 326,656 rounds with 8 drain tasks. "
                      "1,024 jobs take 256 rounds each.", text)
        self.assertIn("Spread starts one every 64 jobs (7 pool-eligible sites).", text)
        self.assertIn("| parallel 1 | adaptive | 16,384 | 4 | 85.0% | 25.0% | 0.008 | 0.002 | 4.00× |", text)
        self.assertIn("| sequential | bounded | 128 | 512 | 10.0% | 0.2% | 0.002 | 0.004 | 0.50× |", text)
        self.assertEqual(text.count("| fixed |"), len(scaling.THREADS))
        self.assertIn("- parallel 8 — prefix bounded, spread fixed", text)

    def test_collection_measures_only_the_six_cases_from_the_placement_build(self):
        selectors = []

        def build(folder, deadline, placement=False):
            self.assertTrue(placement)
            return {n: f"native-{n}" for n in scaling.THREADS}, {"fan": 8, "shared": 8, "shared_uneven": 7,
                                                                 "shared_spread": 6}

        def measure(binaries, selector, expected, scopes, deadline, grains=None):
            selectors.append((selector, expected, scopes))
            return [{"executor": "parallel" if n else "sequential", "threads": n, "median_ns": 10,
                     "speedup_vs_one": 1, "grain": grains[n]} for n in scaling.THREADS]

        with patch.object(scaling, "runner", return_value=HOST), patch.object(scaling, "build", side_effect=build), \
                patch.object(scaling, "measure", side_effect=measure), \
                patch.object(scaling, "uneven_reference", return_value=b"42\n"), \
                patch.object(scaling, "spread_reference", return_value=b"43\n"), \
                patch.object(scaling, "collect") as collect:
            report = scaling.collect_placement()
        collect.assert_not_called()
        self.assertEqual(selectors, [("u", b"42\n", 1), ("x", b"43\n", 1), ("v", b"42\n", 1), ("y", b"43\n", 1),
                                     ("w", b"42\n", 1), ("z", b"43\n", 1)])
        self.assertEqual(list(report["cases"]), ["uneven-fixed", "spread-fixed", "uneven-adaptive",
                                                 "spread-adaptive", "uneven-bounded", "spread-bounded"])
        self.assertEqual(report["placement"]["pool_eligible_sites"], {"prefix": 7, "spread": 6})
        self.assertEqual(report["placement"]["verified_sum"], {"prefix": 42, "spread": 43})
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_only_the_flag_selects_the_placement_run(self):
        placed = {"runner": HOST, "placement": scaling.placement_comparison(placement_cases())}
        with tempfile.TemporaryDirectory() as folder, patch.object(scaling, "hosted", return_value=True), \
                patch.object(scaling, "collect") as collect, patch.object(scaling, "summary", return_value="sweep\n"), \
                patch.object(scaling, "collect_placement", return_value=placed) as collect_placement:
            collect.return_value = {"default": True}
            output, notes = Path(folder) / "out" / "report.json", Path(folder) / "summary.md"
            scaling.main(["--output", str(output), "--summary", str(notes)])
            collect.assert_called_once_with()
            collect_placement.assert_not_called()
            self.assertEqual(json.loads(output.read_text()), {"default": True})
            self.assertEqual(notes.read_text(), "sweep\n")
            scaling.main(["--placement", "--output", str(output), "--summary", str(notes)])
            collect.assert_called_once_with()
            collect_placement.assert_called_once_with()
            self.assertEqual(json.loads(output.read_text()), placed)
            self.assertIn("expensive job placement", notes.read_text())


if __name__ == "__main__":
    unittest.main()
