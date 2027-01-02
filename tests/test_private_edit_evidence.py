"""Small report fixtures for the CI evidence runner, without compiler workers."""
from copy import deepcopy
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from tools.bench import private_edit_evidence as evidence


def schedule():
    return {"steps": [
        {"kind": "cold", "name": "first request", "files": {"main.crk": "original", "lib.crk": "library"}},
        {"kind": "private", "name": "edit", "files": {"main.crk": "edited", "extra.crk": "extra"}},
        {"kind": "invalid", "name": "broken", "files": {"main.crk": "broken", "lib.crk": None}},
        {"kind": "recovery", "name": "undo", "files": {"main.crk": "edited", "lib.crk": "library"}},
    ]}


class StressEvidenceTests(unittest.TestCase):
    def test_cycle_boundary_restores_the_original_file_set(self):
        original = schedule()
        steps = evidence.repeated_schedule(original, 3)["steps"]
        self.assertEqual(len(steps), 12)
        self.assertEqual(steps[:4], original["steps"])
        self.assertEqual(steps[4], steps[8])
        self.assertEqual(steps[4]["kind"], "reversal")
        self.assertEqual(steps[4]["files"], {"main.crk": "original", "lib.crk": "library", "extra.crk": None})
        self.assertEqual(steps[5:8], original["steps"][1:])

    def test_sustained_cycles_require_reuse_and_repeat_the_same_results(self):
        saved = evidence.repeated_schedule(schedule(), 2)

        def ok(bundle, *, reused):
            return {"outcome": "ok", "bundle": bundle, "resident_kib": 100,
                    "module": {"fallback": None, "reused": reused}}

        fault = {"outcome": "fault", "resident_kib": 110, "published_kept": True,
                 "diagnostic": {"code": "E101", "message": "unknown name"},
                 "module": {"fallback": "E101", "reused": 0}}
        baseline = ok("original", reused=0)
        edited = ok("edited", reused=2)
        report = {"steps": 8, "failures": [], "not_covered": []}
        worker = {"arm": "module", "records": [baseline, edited, fault, edited] * 2, "peak_kib": 130}
        cycles, failures = evidence.stress_evidence(report, saved, worker, 4)
        self.assertEqual(failures, [])
        self.assertEqual(cycles[1]["private_edits_with_reuse"], 1)
        self.assertEqual(cycles[1]["resident_kib"]["max"], 110)
        self.assertEqual(cycles[1]["failed_edits"], 1)
        self.assertEqual(cycles[1]["undo_repairs"], 1)
        worker["records"][5] = {**ok("stale", reused=0), "resident_kib": None}
        _, failures = evidence.stress_evidence(report, saved, worker, 4)
        self.assertTrue(any("changed on reversal" in failure for failure in failures))
        self.assertIn("Stress cycle 2 has no private edits reusing modules", failures)
        self.assertIn("Stress cycle 2 has missing RSS samples", failures)
        worker["records"].pop()
        self.assertIn("Stress worker did not complete the sustained module schedule",
                      evidence.stress_evidence(report, saved, worker, 4)[1])


class InstructionCounterTests(unittest.TestCase):
    def counter(self):
        bench = evidence.private
        with (patch.object(bench.sys, "platform", "linux"), patch.object(bench.platform, "machine", return_value="x86_64"),
              patch.object(bench.ctypes, "CDLL") as library):
            library.return_value.syscall.return_value = 901
            return bench.InstructionCounter()

    def test_instruction_interval_and_descriptor(self):
        counter = self.counter()
        samples = []
        snapshots = [struct.pack("QQQ", *row) for row in ((10, 9, 8), (140, 49, 48))]
        with patch.object(evidence.private.os, "read", side_effect=snapshots):
            counter.record(samples, counter.snapshot(), counter.snapshot())
        self.assertEqual(samples, [130])
        self.assertIsNone(counter.unavailable)
        with patch.object(evidence.private.os, "close") as close:
            counter.close()
            close.assert_called_once_with(901)

    def test_missing_and_partial_intervals(self):
        for result in (b"", OSError("read failed")):
            counter = self.counter()
            with patch.object(evidence.private.os, "read", side_effect=[result]):
                self.assertIsNone(counter.snapshot())
                self.assertIn("read", counter.unavailable)
        for end in ((100, 8, 4), (100, 0, 0), (0, 8, 8)):
            counter = self.counter()
            counts = []
            counter.record(counts, (0, 0, 0), end)
            self.assertTrue(counter.unavailable)
            self.assertFalse(counts)

    def test_incomplete_round_omits_summary_counts(self):
        row = {"ms": [2], "instructions": [100], "modules": 1, "rechecked": [[]]}
        rounds = [{"requests": {"body": row}}, {"requests": {"body": {**row, "instructions": []}}}]
        summary = evidence.private.summary(rounds, "body")
        self.assertIsNone(summary["instructions"])
        self.assertEqual(summary["ms"], 2)


class EmissionEvidenceTests(unittest.TestCase):
    def profile(self, direction="new"):
        def event(number, parent, phase, exclusive, inclusive):
            return {"id": number, "parent_id": parent, "phase": phase, "error": False,
                    "exclusive_ns": exclusive * 1_000_000, "inclusive_ns": inclusive * 1_000_000}

        return {"direction": direction,
                "events": [event(0, None, "module request", 40, 40),
                           event(3, 2, "lower", 1, 1),
                           event(2, 1, "IR join", 2, 3),
                           event(4, 1, "emitter setup", 4, 4),
                           event(5, 1, "C generation", 7, 7),
                           event(6, 1, "fragment publication", 2, 2),
                           event(1, None, "C emission", 3, 19)],
                "counters": {"fragment hits": 0, "bodies emitted": 3, "fragments published": 3,
                             "C generation ns: signatures": 500_000, "C generation ns: bodies": 4_000_000,
                             "C generation ns: runtime selection": 1_000_000, "fragment validation ns": 1_500_000,
                             "C generation ns: native references and linkage": 300_000,
                             "C generation ns: native units": 400_000, "C generation ns: source assembly": 200_000,
                             "linkage graph reused": 1, "linkage graph bytes": 1024, "linkage graph over budget": 0,
                             "fragment decompression ns": 0, "compressed hits": 0,
                             "zstd hits": 0, "packed hit bytes": 0}}

    def test_fragment_clocks_partition_body_time_and_require_real_hits(self):
        profile = self.profile()
        counters = profile["counters"]
        counters.update({"fragment hits": 2, "compressed hits": 1, "fragment decompression ns": 300_000})
        self.assertEqual(evidence.generation_row(profile),
                         ([500_000, 1_500_000, 300_000, 2_200_000, 1_000_000, 1_500_000, 7_000_000], 1))
        for key, value in (("compressed hits", 3), ("compressed hits", 0), ("fragment validation ns", 4_000_000),
                           ("C generation ns: signatures", 3_000_000), ("fragment decompression ns", None)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "C generation counters"):
                evidence.generation_row(dict(profile, counters={**counters, key: value}))

    def test_packed_hit_counts_include_only_compressed_bodies(self):
        profile = self.profile()
        profile["counters"].update({"zstd hits": 1, "packed hit bytes": 35})
        self.assertEqual(evidence.packing_row(profile, 2), (1, 35))
        for hits, size, packed in [(2, 35, 1), (0, 35, 0), (0, 0, 1), (None, 0, 0)]:
            profile["counters"].update({"zstd hits": hits, "packed hit bytes": size})
            with self.assertRaisesRegex(ValueError, "packing"):
                evidence.packing_row(profile, packed)

    def test_linkage_summary_cannot_outgrow_other_generation(self):
        profile = self.profile()
        self.assertEqual(evidence.linkage_row(profile, 900_000), ([300_000, 400_000, 200_000], 1, 1024, 0))
        with self.assertRaisesRegex(ValueError, "linkage"):
            evidence.linkage_row(profile, 899_999)
        profile["counters"]["linkage graph over budget"] = 1
        with self.assertRaisesRegex(ValueError, "linkage"):
            evidence.linkage_row(profile, 900_000)
        profile["counters"]["linkage graph bytes"] = 0
        profile["counters"]["linkage graph reused"] = 0
        self.assertEqual(evidence.linkage_row(profile, 900_000)[1:], (0, 0, 1))
        profile["counters"]["linkage graph reused"] = 2
        with self.assertRaisesRegex(ValueError, "linkage"):
            evidence.linkage_row(profile, 900_000)

    def test_profile_breakdown_does_not_count_nested_time_twice(self):
        times, counts = evidence.emission_row(self.profile())
        self.assertEqual(times, [ms * 1_000_000 for ms in (2, 4, 7, 2, 1, 3, 19)])
        self.assertEqual(counts, [0, 3, 3])

    def test_rejects_missing_or_inconsistent_profile_data(self):
        profile = self.profile()
        profile["events"][1]["exclusive_ns"] += 1
        with self.assertRaisesRegex(ValueError, "Unreconciled phase lower"):
            evidence.emission_row(profile)
        profile = self.profile()
        profile["events"].pop(-2)
        with self.assertRaisesRegex(ValueError, "Incomplete C emission phases"):
            evidence.emission_row(profile)
        profile = self.profile()
        del profile["counters"]["fragment hits"]
        with self.assertRaisesRegex(ValueError, "Incomplete C emission counters"):
            evidence.emission_row(profile)

    def paired_profiles(self):
        edits = evidence.private.APP_EDITS["kv"]
        workers = {}
        for position, arm in enumerate(("base", "candidate"), 1):
            passes = {key: [self.profile(), self.profile("old")] for key in edits}
            workers[arm] = [{"round": 1, "position": position, "failures": [], "passes": passes,
                             "answers_compared": 3 + 9 * len(edits)}]
        return {"emit_c": True, "profile_passes": True, "profile_bodies": True, "samples": 1,
                "rounds": 1, "failures": [], "projects": {"kv": workers}}

    def test_first_edit_compares_against_a_repeat_on_each_tree(self):
        report = self.paired_profiles()
        workers = report["projects"]["kv"]
        workers["base"][0]["first_store_pass"] = self.profile()
        with self.assertRaisesRegex(ValueError, "both trees"):
            evidence.describe_paired_profiles(report)
        first = workers["candidate"][0]["first_store_pass"] = self.profile()
        first["events"][0].update(exclusive_ns=42_000_000, inclusive_ns=42_000_000)
        text = evidence.describe_paired_profiles(report).split("### First store.crk edit, round 1")[1]
        self.assertIn("| module request | 40.000 | 40.000 | +0.000 | 42.000 | 40.000 | +2.000 |", text)
        self.assertIn("| Total | 59.000 | 59.000 | +0.000 | 61.000 | 59.000 | +2.000 |", text)
        first["events"][0]["error"] = True
        with self.assertRaisesRegex(ValueError, "Unreconciled phase"):
            evidence.describe_paired_profiles(report)

    def test_setup_walks_are_nested_and_old_profiles_are_distinct_from_zero(self):
        report = self.paired_profiles()
        workers = report["projects"]["kv"]
        for runs in workers.values():
            runs[0]["first_store_pass"] = self.profile()
        run = workers["candidate"][0]
        first = run["first_store_pass"]["counters"]
        first.update({"prior declarations": 2, "prior declaration ns": 1_000_000,
                      "current declarations": 3, "current declaration ns": 2_000_000})
        run["passes"]["store.crk"][0]["counters"].update(first | {"prior declarations": 0, "prior declaration ns": 0})
        text = evidence.describe_paired_profiles(report)
        self.assertIn("| base | first | n/a | n/a |", text)
        self.assertIn("| candidate | first | 2 / 1.000 | 3 / 2.000 |", text)
        self.assertIn("| candidate | repeat | 0 / 0.000 | 3 / 2.000 |", text)
        for value in (None, False, -1, 0, 4):
            first["prior declarations"] = value
            with self.assertRaisesRegex(ValueError, "declaration counters"):
                evidence.describe_paired_profiles(report)
        first.update({"prior declarations": 2, "prior declaration ns": 2_000_001})
        with self.assertRaisesRegex(ValueError, "declaration counters"):
            evidence.describe_paired_profiles(report)

    def test_paired_profiles_charge_repeated_passes_once_and_keep_undo_separate(self):
        report = self.paired_profiles()
        profile = report["projects"]["kv"]["candidate"][0]["passes"]["store.crk"][0]
        events = profile["events"]
        events[0]["exclusive_ns"] -= 2_000_000
        events[0]["inclusive_ns"] += 1_000_000
        events.append(dict(events[1], id=7, parent_id=0, exclusive_ns=3_000_000, inclusive_ns=3_000_000))
        rows = evidence.describe_paired_profiles(report)
        edit = rows.split("### store.crk edit, round 1")[1].split("###")[0]
        undo = rows.split("### store.crk undo, round 1")[1].split("###")[0]
        self.assertIn("| lower | 1.000 | 4.000 | +3.000 |", edit)
        self.assertIn("| module request | 40.000 | 38.000 | -2.000 |", edit)
        self.assertIn("| Total | 59.000 | 60.000 | +1.000 |", edit)
        self.assertIn("| Total | 59.000 | 59.000 | +0.000 |", undo)

    def test_paired_profiles_require_matched_verified_workers_and_intact_phase_trees(self):
        for fault in ("position", "answers", "error", "direction", "orphan", "duplicate", "phase", "time"):
            with self.subTest(fault=fault):
                report = self.paired_profiles()
                worker = report["projects"]["kv"]["base"][0]
                profile = worker["passes"]["store.crk"][1]
                events = profile["events"]
                if fault == "position": worker["position"] = 2
                if fault == "answers": worker["answers_compared"] -= 1
                if fault == "error": events[0]["error"] = True
                if fault == "direction": profile["direction"] = "new"
                if fault == "orphan": events.append(dict(events[1], id=7, parent_id=9))
                if fault == "duplicate": events.append(events[1])
                if fault == "phase": events[1]["phase"] = "other"
                if fault == "time": events[0]["exclusive_ns"] -= 1
                with self.assertRaises(ValueError):
                    evidence.describe_paired_profiles(report)

    def test_require_candidate_edit_undo_and_repair_on_all_applications(self):
        report = {"emit_c": True, "profile_passes": True, "profile_bodies": True,
                  "samples": 1, "rounds": 1, "failures": [], "projects": {}}
        for name, edits in evidence.private.APP_EDITS.items():
            passes = {key: [self.profile(), self.profile("old")] for key in edits}
            worker = {"answers_compared": 3 + 9 * len(edits), "passes": passes}
            report["projects"][name] = {"candidate": [worker], "base": [{}]}
        table = evidence.describe_profiles(report)
        for name in ("kv", "formatter", "build_tool"):
            self.assertIn(f"| {name} | 1 |", table)
        self.assertIn("| undo | 2.000 | 4.000 | 7.000 | 2.000 | 1.000 | 3.000 | 19.000 | 0 | 3 | 3 |", table)
        self.assertIn("| undo | 0.500 | 1.500 | 0.000 | 2.500 | 1.000 | 1.500 | 7.000 | 0 | 0 | 0 |", table)
        self.assertIn("| undo | 0.300 | 0.400 | 0.200 | 1 | 1024 | 0 |", table)
        kv = report["projects"]["kv"]["candidate"][0]
        counters = kv["passes"]["store.crk"][0]["counters"]
        counters["signature declarations reused"] = 17
        self.assertIn(" | 0 | 0 | 0 | 17 |", evidence.describe_profiles(report))
        self.assertIn(" | 0 | 0 | 0 | n/a |", table)
        for invalid in (-1, "n/a", None, True, 1.0):
            counters["signature declarations reused"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "signature declaration count"):
                evidence.describe_profiles(report)
        del counters["signature declarations reused"]
        kv["answers_compared"] -= 1
        with self.assertRaisesRegex(ValueError, "did not verify"):
            evidence.describe_profiles(report)
        kv["answers_compared"] += 1
        kv["passes"]["store.crk"].pop()
        with self.assertRaisesRegex(ValueError, "missing edit or undo"):
            evidence.describe_profiles(report)


class ControlWorkflowTests(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/private-edit-evidence.yml").read_text(
        encoding="utf-8")

    def test_phase_comparison_reuses_the_existing_sustained_profile(self):
        step = self.workflow.split("      - name: Profile both KV revisions", 1)[1].split("      - name:", 1)[0]
        self.assertIn("matrix.task == 'sustained' && github.event_name == 'pull_request'", step)
        self.assertEqual(step.count("benchmark_private_edits.py"), 1)
        self.assertIn('--paired-profiles "$out/paired-profiles.json" | tee "$out/paired-phases.md"', step)
        self.assertIn('"$out/paired-phases.md" >> "$GITHUB_STEP_SUMMARY"', step)

    def test_control_uses_both_hosts_on_compiler_changes_and_manual_replays(self):
        for path in ("crank_lang/frontend/**", "crank_lang/incremental/**", "crank_lang/backends/c/backend.py"):
            self.assertIn(f"      - {path}", self.workflow.split("permissions:", 1)[0].splitlines())
        self.assertIn("""'pull_request' && '["sustained","paired","control"]'""", self.workflow)
        self.assertIn("""inputs.kv_control && '["control"]'""", self.workflow)
        self.assertIn("arch: [x64, arm64]", self.workflow)
        self.assertNotIn("task: control, arch:", self.workflow)
        self.assertIn("matrix.arch == 'arm64' && 'ubuntu-24.04-arm' || 'ubuntu-24.04'", self.workflow)
        self.assertIn("private-edits-${{ matrix.task }}-${{ matrix.arch }}-", self.workflow)

    def test_same_host_control_keeps_both_trials_in_one_loop(self):
        step = self.workflow.split("if: matrix.task == 'control'", 1)[1].split("      - name:", 1)[0]
        self.assertIn('git worktree add --detach "$RUNNER_TEMP/base" HEAD^', step)
        self.assertIn("for arm in comparison control; do", step)
        self.assertIn('if [[ "$arm" == control ]]; then base="$GITHUB_WORKSPACE"; fi', step)
        self.assertIn('--base "$base"', step)
        self.assertIn("--projects kv --collection off --emit-c --samples 3 --rounds 6", step)
        self.assertIn('--kv-control "$out/comparison.json" "$out/control.json"', step)


class PairedKVEvidenceTests(unittest.TestCase):
    def report(self):
        launches = []

        def worker(tree, project, samples, folder, options):
            launches.append(tree)
            cold = [100, 103, 206, 200][len(launches) - 1]
            requests = {"cold": {"ms": [cold] * samples}, "no change": {"ms": [2] * samples}}
            requests.update({label: {"ms": [204, 206] * samples} for label in evidence.private.KV_EDITS})
            by_edit = {label: {"new": 16_000_000, "old": 17_000_000} for label in evidence.private.KV_EDITS}
            by_edit["commands.crk"]["old"] = 20_000_001
            return {"requests": requests, "answers_compared": 8 * samples + 7, "failures": [],
                    "memory": {"by_edit": by_edit, "after_edit_bytes": 20_000_001}}

        with patch.object(evidence.private, "_commit"), patch.object(evidence.private, "prepare"), \
                patch.object(evidence.private, "_launch", side_effect=worker):
            report = evidence.private.run({"base": "old", "candidate": "new"}, ["kv"], 3, 2,
                                          collection="off", emit_c=True)
        self.assertEqual(launches, ["old", "new", "new", "old"])
        return report

    def six_rounds(self):
        comparison = self.report()
        comparison["rounds"] = 6
        comparison["trees"] = {"base": {"commit": "abc"}, "candidate": {"commit": "def"}}
        for workers in comparison["projects"]["kv"].values():
            workers[:] = [dict(deepcopy(workers[i % 2]), round=i + 1) for i in range(6)]
        control = deepcopy(comparison)
        control["trees"]["base"]["commit"] = "def"
        for worker in control["projects"]["kv"]["candidate"]:
            worker["requests"]["cold"]["ms"] = [100 if worker["round"] % 2 else 200] * 3
        return comparison, control

    def test_control_requires_the_same_revision_and_balanced_order(self):
        comparison, control = self.six_rounds()
        with self.assertRaisesRegex(ValueError, "both control arms"):
            evidence.describe_control(comparison, comparison)
        text = evidence.describe_control(comparison, control)
        self.assertIn("| cold | +3.00% (+3.00% to +3.00%) | +0.00%", text)
        control["projects"]["kv"]["base"][4]["position"] = 2
        with self.assertRaisesRegex(ValueError, "launch order"):
            evidence.describe_control(comparison, control)
        with self.assertRaisesRegex(ValueError, "2 unprofiled"):
            evidence.describe_paired_kv(comparison)

    def test_store_target_distinguishes_slow_undos_and_excludes_same_revision_control(self):
        comparison, control = self.six_rounds()
        for worker in comparison["projects"]["kv"]["candidate"]:
            worker["requests"]["store.crk"]["ms"] = [199, 205, 200, 201, 202, 207]
        text = evidence.describe_control(comparison, control)
        self.assertIn("| candidate | 200.00 | 12/18 | 205.00 | 0/18 | 20,000,001 |", text)
        self.assertIn("| base | 204.00 | 0/18 | 206.00 | 0/18 | 20,000,001 |", text)

    def test_store_sequence_keeps_first_edit_per_round_and_counts_all_undos(self):
        report = self.report()
        one, two = report["projects"]["kv"]["candidate"]
        one["requests"]["store.crk"]["ms"] = [214, 200, 150, 100, 140, 80]
        two["requests"]["store.crk"]["ms"] = [210, 220, 160, 90, 170, 110]
        self.assertIn("| candidate | 212.00 | 155.00 | 105.00 | 1/2 | 6/12 | 9/12 |",
                      evidence.describe_paired_kv(report))

    def test_control_requires_matching_architecture_and_python(self):
        for key in ("machine", "python"):
            comparison, control = self.six_rounds()
            for other in ("other", None):
                control[key] = other
                with self.subTest(key=key, other=other), self.assertRaisesRegex(ValueError, key):
                    evidence.describe_control(comparison, control)

    def test_cold_target_uses_both_ends_of_the_observed_ranges(self):
        comparison, control = self.six_rounds()
        self.assertIn("**above**", evidence.describe_control(comparison, control))
        paired = comparison["projects"]["kv"]["candidate"]
        repeated = control["projects"]["kv"]["candidate"]
        # The last control has a 200 ms base. Either launch direction can mask a regression.
        for value in (160, 250):
            repeated[-1]["requests"]["cold"]["ms"] = [value] * 3
            text = evidence.describe_control(comparison, control)
            self.assertIn("1.250×", text)
            self.assertIn("**unresolved**", text)
        repeated[-1]["requests"]["cold"]["ms"] = [200] * 3
        for worker in paired:
            worker["requests"]["cold"]["ms"] = [101 if worker["round"] % 2 else 202] * 3
        self.assertIn("**within**", evidence.describe_control(comparison, control))
        paired[-1]["requests"]["cold"]["ms"] = [203] * 3
        text = evidence.describe_control(comparison, control)
        self.assertIn("**unresolved**", text)
        self.assertIn("5/6 paired rounds", text)

    def test_orders_and_measured_target_misses_are_visible(self):
        display = evidence.describe_paired_kv(self.report())
        self.assertIn("| 2 | candidate | candidate | 206.00 | 205.00 | 20,000,001 | commands.crk | undo |", display)
        self.assertIn("cold change +3.00%", display)
        self.assertIn("Cold overhead remains unresolved", display)

    def test_cpu_times_follow_the_tree_when_the_launch_order_reverses(self):
        report = self.report()
        self.assertNotIn("Base CPU ms", evidence.describe_paired_kv(report))
        for arm, runs in report["projects"]["kv"].items():
            for run in runs:
                requests = run["requests"]
                cost = (10 if arm == "base" else 20) + run["round"]
                requests["no change"]["cpu_ms"] = [0, cost / 10, 8]
                requests["store.crk"]["cpu_ms"] = [cost, cost + 1] * 3
        text = evidence.describe_paired_kv(report)
        self.assertIn("| 1 | no change | 2.00 | 1.10 | 2.00 | 2.10 |", text)
        self.assertIn("| 2 | store.crk | 205.00 | 12.50 | 205.00 | 22.50 |", text)
        for bad in (None, [], [1, 2], [1, -1, 2], [1, True, 2], [1, float("nan"), 2]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "candidate round 2 .* CPU times"):
                report["projects"]["kv"]["candidate"][1]["requests"]["no change"]["cpu_ms"] = bad
                evidence.describe_paired_kv(report)

    def test_order_and_both_arms_have_to_be_complete(self):
        report = self.report()
        base = report["projects"]["kv"]["base"][1]
        base["position"] = 1
        with self.assertRaisesRegex(ValueError, "launch order"):
            evidence.describe_paired_kv(report)
        base["position"] = 2
        base["memory"]["after_edit_bytes"] -= 1
        with self.assertRaisesRegex(ValueError, "base: .*retained bytes"):
            evidence.describe_paired_kv(report)
        base["memory"]["after_edit_bytes"] += 1
        candidate = report["projects"]["kv"]["candidate"][0]
        candidate["requests"]["cold"]["ms"][0] = 0
        with self.assertRaisesRegex(ValueError, "candidate: .*invalid timings"):
            evidence.describe_paired_kv(report)
        candidate["requests"]["cold"]["ms"].pop(0)
        with self.assertRaisesRegex(ValueError, "did not measure"):
            evidence.describe_paired_kv(report)


class KVEvidenceTests(unittest.TestCase):
    def test_target_is_observed_and_both_directions_are_required(self):
        requests = {"cold": {"ms": [350]}, "no change": {"ms": [150]},
                    **{label: {"ms": [210, 230]} for label in evidence.private.KV_EDITS}}
        memory = {"after_edit_bytes": 17_000_000,
                  "by_edit": {label: {"new": 17_000_000, "old": 17_000_000} for label in evidence.private.KV_EDITS}}
        worker = {"requests": requests, "answers_compared": 15, "memory": memory}
        report = {"emit_c": True, "collection": "off", "failures": [],
                  "projects": {"kv": {"candidate": [worker]}}}
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertEqual(failures, [])
        self.assertEqual(kv["store_median_ms"], 220)
        self.assertEqual(kv["store_range_ms"], [210, 230])
        self.assertEqual(kv["target_ms"], 200)
        self.assertEqual(kv["request_ms"]["cold"], {"samples": 1, "min": 350, "median": 350, "max": 350})
        self.assertEqual(kv["request_ms"]["main.crk"]["median"], 220)
        self.assertIsNone(kv["compiler_instructions"])
        for row in requests.values():
            row["instructions"] = [100, 201][:len(row["ms"])]
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertFalse(failures)
        self.assertEqual(kv["compiler_instructions"]["store.crk"],
                         {"samples": 2, "min": 100, "median": 150.5, "max": 201})
        record = {"schedule_sha256": "fixture", "steps": 0, "module_peak_kib": None, "cycles": [], "failures": []}
        self.assertIn("| store.crk | 2 | 100 | 150.5 | 201 |", evidence.describe({**record, "kv": kv}))
        worker["counter_unavailable"] = "denied"
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertFalse(failures)
        self.assertIsNone(kv["compiler_instructions"])
        display = evidence.describe({**record, "kv": kv})
        self.assertIn("| candidate | 210.00 | n/a | 230.00 | 0/1 | 0/2 | 0/2 |", display)
        self.assertIn("Round 1 reported denied", display)
        self.assertIn("| commands.crk | 2 | 210.0 | 220.0 | 230.0 |", display)
        requests["store.crk"]["ms"].pop()
        memory["by_edit"]["store.crk"].pop("old")
        worker["answers_compared"] -= 1
        _, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertEqual(len(failures), 3)


if __name__ == "__main__":
    unittest.main()
