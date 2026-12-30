"""Offline checks for the side by side grain comparison on uneven work. Never build or run here."""
import copy
import json
import unittest

from tools.bench import task_scaling as scaling


JOBS = scaling.CASES["tiny"][0] * 8
MEDIANS = {"uneven-fixed": 4000, "uneven-adaptive": 8000, "uneven-bounded": 2000}


def uneven_cases(sites=7):
    cases = {}
    for name, duration in MEDIANS.items():
        rows = [{"executor": "parallel" if n else "sequential", "threads": n, "median_ns": duration,
                 "ns_per_scope": duration, "speedup_vs_one": 1, "grain": scaling.expected_grain(name, JOBS, n)}
                for n in scaling.THREADS]
        cases[name] = {"scopes": 1, "tasks_per_scope": 8, "jobs": JOBS, "total_rounds": scaling.uneven_total(JOBS),
                       "pool_eligible_sites": sites, "verified_sum": 42, "rows": rows}
    return cases


def report(grain=None):
    cases = uneven_cases()
    cases["batched"] = {"jobs_per_task": 64, "jobs": JOBS, "rows": []}
    for case in cases.values():
        case["rows"] = []
    result = {"runner": {"cpu_model": "synthetic", "available_cpus": 4, "logical_cpus": 8}, "cases": cases,
              "crossover_rounds": {}, "batch_speedup": {}, "adaptive_speedup": {},
              "uneven_adaptive_speedup": {}, "uneven_bounded_speedup": {}}
    if grain:
        result["uneven_grain"] = grain
    return result


class GrainComparisonTests(unittest.TestCase):
    def test_policies_are_compared_at_matched_participants_with_per_scope_costs(self):
        cases = uneven_cases()
        before = copy.deepcopy(cases)
        grain = scaling.grain_comparison(cases)
        self.assertEqual(cases, before)
        self.assertEqual(json.loads(json.dumps(grain)), grain)
        self.assertEqual(grain["cases"], {"fixed": "uneven-fixed", "adaptive": "uneven-adaptive",
                                          "capped": "uneven-bounded"})
        self.assertEqual((grain["jobs"], grain["total_rounds"], grain["scopes"]), (65536, 326_656, 1))
        self.assertEqual((grain["participants"], grain["pool_eligible_sites"]), (8, 7))
        self.assertEqual((grain["heavy_jobs"], grain["heavy_rounds"]), (1024, 256))
        self.assertEqual((grain["fixed_grain"], grain["max_grain"]), (64, 128))
        self.assertEqual([(row["executor"], row["threads"]) for row in grain["rows"]],
                         [("sequential", None), ("parallel", 1), ("parallel", 2), ("parallel", 4), ("parallel", 8)])
        for row in grain["rows"]:
            self.assertEqual(list(row["policies"]), ["fixed", "adaptive", "capped"])
            self.assertEqual(row["lowest_median"], "capped")

        one = grain["rows"][1]["policies"]
        self.assertEqual({policy: (v["grain"], v["claims"], v["heavy_claims"], v["largest_claim_rounds"])
                          for policy, v in one.items()},
                         {"fixed": (64, 1024, 16, 16_384), "adaptive": (16_384, 4, 1, 277_504),
                          "capped": (128, 512, 8, 32_768)})
        self.assertEqual({policy: v["speedup_vs_fixed"] for policy, v in one.items()},
                         {"fixed": 1, "adaptive": .5, "capped": 2})
        capped = one["capped"]
        self.assertEqual((capped["median_ns"], capped["ns_per_scope"], capped["speedup_vs_one"]), (2000, 2000, 1))
        self.assertEqual(capped["ns_per_claim"], 2000 / 512)
        self.assertEqual(capped["ns_per_job"], 2000 / 65536)
        self.assertEqual(capped["ns_per_round"], 2000 / 326_656)
        self.assertEqual(capped["largest_claim_share"], 32_768 / 326_656)
        self.assertGreater(one["adaptive"]["largest_claim_share"], .8)

        eight = grain["rows"][4]["policies"]
        self.assertEqual((eight["adaptive"]["grain"], eight["adaptive"]["claims"]), (2048, 32))
        self.assertEqual(eight["adaptive"]["largest_claim_rounds"], 263_168)
        self.assertEqual(eight["capped"], one["capped"])

    def test_per_scope_cost_divides_by_scopes(self):
        cases = uneven_cases()
        for case in cases.values():
            case["scopes"] = 4
        fixed = scaling.grain_comparison(cases)["rows"][0]["policies"]["fixed"]
        self.assertEqual((fixed["ns_per_scope"], fixed["ns_per_claim"]), (1000, 1000 / 1024))

    def test_unmatched_cases_fail_closed(self):
        for field in ("jobs", "total_rounds", "verified_sum", "scopes", "tasks_per_scope", "pool_eligible_sites"):
            for name in ("uneven-adaptive", "uneven-bounded"):
                cases = uneven_cases()
                cases[name][field] = 0
                with self.subTest(field=field, name=name):
                    with self.assertRaisesRegex(ValueError, f"grain comparison differs in {field}"):
                        scaling.grain_comparison(cases)
        cases = uneven_cases()
        cases["uneven-bounded"]["rows"].reverse()
        with self.assertRaisesRegex(ValueError, "grain comparison differs in threads"):
            scaling.grain_comparison(cases)
        cases = uneven_cases()
        del cases["uneven-adaptive"]["rows"][-1]
        with self.assertRaisesRegex(ValueError, "grain comparison differs in threads"):
            scaling.grain_comparison(cases)
        cases = uneven_cases()
        cases["uneven-bounded"]["rows"][0]["grain"] = 0
        with self.assertRaisesRegex(ValueError, "grain 0 in uneven-bounded"):
            scaling.grain_comparison(cases)

    def test_summary_adds_the_table_and_still_reads_older_reports(self):
        heading = "### Uneven shared batch, grain policies side by side"
        older = scaling.summary(report())
        self.assertNotIn(heading, older)
        text = scaling.summary(report(scaling.grain_comparison(uneven_cases())))
        self.assertTrue(text.startswith(older.rstrip("\n")))
        self.assertIn(heading, text)
        self.assertIn("same 65,536 jobs and 326,656 rounds with 8 drain tasks, 7 of them pool eligible", text)
        self.assertIn("| parallel 1 | adaptive | 16,384 | 4 | 85.0% | 0.008 | 0.0 | 0.50× |", text)
        self.assertIn("| sequential | capped | 128 | 512 | 10.0% | 0.002 | 0.0 | 2.00× |", text)
        self.assertEqual(text.count("| fixed |"), len(scaling.THREADS))


if __name__ == "__main__":
    unittest.main()
