"""Small interpreter checks and synthetic clocks for the manual JSONL experiment."""
import io
from collections import Counter
import json
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from tools.bench import task_jsonl as trial
from program_runs import Interpreted


class JsonlPartitionTests(unittest.TestCase):
    def test_same_objects_different_layouts(self):
        prefix, spread = trial.records("prefix", 128), trial.records("spread", 128)
        uniform = trial.records("uniform", 128)
        self.assertEqual(sum(map(len, uniform)), sum(map(len, prefix)))
        self.assertEqual(max(map(len, uniform)) - min(map(len, uniform)), 1)
        self.assertCountEqual(prefix, spread)
        self.assertEqual(trial.reference(prefix)[0], trial.reference(spread)[0])
        self.assertNotEqual(trial.reference(prefix)[1], trial.reference(spread)[1])
        self.assertEqual([i for i, line in enumerate(spread) if len(line) > 1024], [0, 64])
        self.assertEqual([i for i, line in enumerate(prefix) if len(line) > 1024], [0, 1])
        for layout in (prefix, spread):
            parts = trial.partition_sizes(layout, "bytes")
            self.assertLessEqual(len(parts), 16)
            self.assertEqual(sum(parts), sum(map(len, layout)))
            self.assertGreater(min(parts), 0)
            self.assertEqual(parts[0], len(layout[0]))  # indivisible long line
            self.assertLess(max(parts), max(trial.partition_sizes(layout, "cap-128")))

    def test_caps_split_equal_bytes_into_different_claim_counts(self):
        lines = [b"x\n"] * 8193
        for policy, grain in (("cap-64", 64), ("cap-128", 128), ("cap-256", 256)):
            self.assertEqual(trial.partition_sizes(lines, policy), [2 * grain] * (8192 // grain) + [2])
        self.assertEqual(trial.partition_sizes(lines, "indexed"), trial.partition_sizes(lines, "adaptive"))
        self.assertEqual(trial.partition_sizes(lines, "adaptive")[0], 1026)

    def test_all_paths_process_every_line_once_and_cancel_at_a_whole_claim(self):
        program = Interpreted(trial.SOURCE, 1_000_000)
        lines = [json.dumps({"message": "x" * size, "id": i + 1}).encode() + b"\n"
                 for i, size in enumerate([512, 3, 5, 1, 200, 1, 3, 4, 5, 6, 8, 10, 4, 12, 4, 5, 6])]
        checksum = sum((i + 1) * (len(line) - 1) for i, line in enumerate(lines))
        cases = list(trial.POLICIES.items())
        cases.extend((name, code.upper()) for name, code in trial.POLICIES.items() if name != "serial")
        for policy, selector in cases:
            with self.subTest(policy=policy, selector=selector):
                status, output, error = program.run([selector], b"".join(lines))
                self.assertEqual(status, 0, error)
                total, ordered, rows, claims, prep, run = map(int, output.split())
                self.assertEqual(total, checksum)
                self.assertEqual((total, ordered, rows), trial.reference(lines))
                parts = trial.partition_sizes(lines, policy)
                self.assertEqual(claims, len(parts))
                self.assertGreaterEqual(min(prep, run), 0)
                if policy != "serial":
                    status, output, error = program.run([selector + "!"], b"".join(lines))
                    self.assertEqual(status, 0, error)
                    prefix = b"".join(lines)[:parts[0]].splitlines(keepends=True)
                    self.assertEqual(tuple(map(int, output.split()[:4])), (*trial.reference(prefix), 1))

    def test_verify_every_offset_and_reject_unterminated_input(self):
        program = Interpreted(trial.SOURCE, 1_000_000)
        for data in (b"\n", b"\n\n{}", b"\n\n{}\n", b"abc\r\n" + b"x" * 511 + b"\n", b""):
            with self.subTest(data=data[:8]):
                status, output, error = program.run(["v"], data)
                if data.endswith(b"\n"):
                    self.assertEqual(status, 0, error)
                    self.assertEqual(tuple(map(int, output.split())), (data.count(b"\n"), len(data)))
                else:
                    self.assertNotEqual(status, 0)
        lines = [b'{"id":2}\n'] * 16
        for wrong in (b"15 144", b"16 143"):
            with patch.object(trial, "invoke", return_value=(wrong, 1)), self.assertRaises(ValueError):
                trial.trial("mock", lines, None, 1, smoke=True)

    def test_paired_speedup_includes_cost_of_preparing_claims(self):
        lines = [b'{"id":2}\n'] * 16
        passes, probes = [], []

        def fake(binary, policy, source, deadline, expected, *, cancel=False, search=False):
            if cancel:
                probes.append((policy, search))
                self.assertEqual(expected, (16, 16, 1, 1))
                return None
            passes.append((policy, search))
            self.assertEqual(expected, (256, 2176, 16, 1 if policy == "serial" else 16))
            prep, run = (0, 100) if policy == "serial" else (80, 45)
            if policy == "indexed": run = 70
            if policy == "cap-128": run = 20
            if search: prep //= 2
            return dict(prepare_ns=prep, run_ns=run, total_ns=prep + run, wall_ns=200)

        with patch.object(trial, "sample", side_effect=fake), patch.object(trial, "invoke", return_value=(b"16 144", 0)):
            data = trial.trial("mock", lines, None, 1)
        self.assertCountEqual(probes, [(p, arm) for p in set(trial.POLICIES) - {"serial"} for arm in (True, False)])
        self.assertEqual(data["verified_offsets"], 17)
        self.assertEqual(len(passes), 602)
        self.assertEqual([arm for _, arm in passes[14::14]], [True, False] * 21)
        # The old order is preserved within each arm and the combined
        # measurement stream still balances policy transitions.
        for arm in (True, False, None):
            order = [p for p, search in passes if arm is None or arm == search]
            warmup, n = (14, 2) if arm is None else (7, 1)
            self.assertEqual(Counter(zip(order[warmup - 1:-1], order[warmup:], strict=True)),
                             {(a, b): 7 * n for a in trial.POLICIES for b in trial.POLICIES if a != b})
            for slot in range(7):
                self.assertEqual(Counter(order[warmup + slot::7]), {name: 6 * n for name in trial.POLICIES})
        candidate = data["search_policies"]["bytes"]
        self.assertEqual(candidate["vs_scan"], {"total_ns": 125 / 85, "wall_ns": 1.0, "prepare_ns": 2.0})
        self.assertEqual(candidate["faster_than_scan"], 42)
        self.assertEqual(data["search_policies"]["serial"]["vs_scan"], {"total_ns": 1, "wall_ns": 1})
        row = data["policies"]["bytes"]
        self.assertEqual(row["paired_speedup"], {"wall_ns": 1.0, "total_ns": 0.8})
        self.assertEqual(row["p95_total_ns"], 125)
        self.assertEqual(row["vs_indexed"]["total_ns"], 1.2)
        self.assertEqual(row["vs_cap_128"]["total_ns"], 0.8)
        self.assertEqual(row["vs_adaptive"]["total_ns"], 1)
        self.assertEqual(row["faster_than_adaptive"], 0)
        self.assertEqual(row["participants"], 4)
        self.assertEqual(data["policies"]["indexed"]["participants"], 1)
        self.assertEqual(data["policies"]["cap-128"]["faster_than_adaptive"], 42)
        self.assertEqual(row["cancelled_after_rows"], 1)
        self.assertEqual(len(row["samples"]), 42)
        text = trial.summary({"runner": {"architecture": "test", "available_cpus": 4}, "layouts": {"prefix": data}})
        self.assertIn("0.80× | 1.00×", text)

    def test_full_size_smoke_checks_cap_selectors_and_discards_measurements(self):
        # Independent native selector contract on equal-sized rows. Tiny
        # interpreter fixtures have identical grains for all three caps.
        self.assertEqual(trial.ROWS, 16_384)
        lines = [b'{"id":2}\n'] * trial.ROWS
        claims = {"s": 1, "i": 16, "a": 16, "b": 16, "l": 256, "c": 128, "h": 64}
        selectors = []

        def native(command, **kwargs):
            selector = command[1]
            selectors.append(selector)
            if selector == "v":
                return SimpleNamespace(stdout=f"{trial.ROWS} {9 * trial.ROWS}".encode())
            groups = claims[selector[0].lower()]
            rows = trial.ROWS
            if selector.endswith("!"):
                rows //= groups
                groups = 1
            prep = int(selector != "s")
            return SimpleNamespace(stdout=f"{16 * rows} {8 * rows * (rows + 1)} {rows} {groups} {prep} 1".encode())

        with patch.object(trial.subprocess, "run", side_effect=native):
            data = trial.trial("mock", lines, io.BytesIO(), float("inf"), smoke=True)
            indexed = [key for key in claims if key != "s"]
            variants = indexed + [key.upper() for key in indexed]
            self.assertCountEqual(selectors, ["v", "s", "s"] + variants + [key + "!" for key in variants])
            for cap in (64, 128, 256):
                row = data["policies"][f"cap-{cap}"]
                self.assertEqual(row["cancelled_after_rows"], cap)
                self.assertEqual(len(row["claim_bytes"]), trial.ROWS // cap)
                self.assertFalse(row["samples"])
                self.assertEqual(data["search_policies"][f"cap-{cap}"], row)
            with patch.dict(trial.POLICIES, {"cap-64": "c"}), self.assertRaises(ValueError):
                trial.trial("mock", lines, io.BytesIO(), float("inf"), smoke=True)
        text = trial.summary({"runner": {"architecture": "test"}, "smoke": True})
        self.assertIn("16,384", text)
        self.assertNotIn("speedup", text)
        workflow = (trial.tasks.ROOT / ".github/workflows/task-jsonl.yml").read_text()
        for path in ("benchmarks/task-jsonl/main.crk", "tools/bench/task_jsonl.py", "tests/test_task_jsonl.py"):
            self.assertIn(f"- {path}", workflow)
        self.assertIn("pull_request:", workflow)
        self.assertIn("tools.bench.task_jsonl --smoke", workflow)

    def test_cancelled_sample_checks_prefix_and_allows_idle_worker_clock(self):
        with patch.object(trial.subprocess, "run", return_value=SimpleNamespace(stdout=b"18 18 1 1 8 0")) as run:
            trial.sample("mock", "cap-64", io.BytesIO(), float("inf"), (18, 18, 1, 1), cancel=True)
            self.assertEqual(run.call_args.args[0], ["mock", "l!"])
            with self.assertRaises(ValueError):
                trial.sample("mock", "cap-64", io.BytesIO(), float("inf"), (18, 18, 2, 1), cancel=True)

    def test_refuses_bad_checksum_claim_count_and_timings(self):
        for output in (b"99 72 2 1 4 8", b"42 71 2 1 4 8", b"42 72 1 1 4 8",
                       b"42 72 2 2 4 8", b"42 72 2 1 -1 8", b"42 72 2 1 3 0"):
            with self.subTest(output=output), patch.object(trial.subprocess, "run", return_value=SimpleNamespace(stdout=output)):
                with self.assertRaises(ValueError):
                    trial.sample("mock", "bytes", io.BytesIO(), float("inf"), (42, 72, 2, 1))

    def test_manual_only_and_deadline(self):
        with patch.object(trial.tasks, "hosted", return_value=False), redirect_stderr(io.StringIO()), \
                patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
            trial.main(["--output", "ignored", "--summary", "ignored"])
        collect.assert_not_called()
        with self.assertRaises(TimeoutError):
            trial.sample("mock", "bytes", io.BytesIO(), 0, (42, 72, 2, 1))


class SustainedJsonlTests(unittest.TestCase):
    def test_batch_is_rebuilt_and_cancellation_does_not_leak_into_the_next_batch(self):
        program = Interpreted(trial.SOURCE, 1_000_000)
        lines = [b'{"id":2}\n', b'{"id":4}\n']
        for selector in ("s8", "a8", "C8", "A?", "c?"):
            with self.subTest(selector=selector):
                status, output, error = program.run([selector], b"".join(lines))
                self.assertEqual(status, 0, error)
                chunks = [tuple(map(int, row.split()[:4])) for row in output.splitlines()]
                full = (*trial.reference(lines), 1 if selector == "s8" else 2)
                if selector.endswith("?"):
                    self.assertEqual(chunks, [(*trial.reference(lines[:1]), 1), full])
                else:
                    self.assertEqual(chunks, [full] * 8)
        for selector in ("s?", "v8", "C9", "a!8"):
            self.assertNotEqual(program.run([selector], b"".join(lines))[0], 0)

    def test_cluster_layouts_keep_records_and_isolate_claim_boundary(self):
        prefix = trial.records("prefix", 4096)
        positions = {"prefix": 0, "midpoint": 2048, "straddle": 2016, "suffix": 4032}
        claims = {}
        for layout, start in positions.items():
            lines = trial.records(layout, 4096)
            self.assertCountEqual(lines, prefix)
            self.assertEqual(lines[start:start + 64], prefix[:64])
            claims[layout] = max(trial.partition_sizes(lines, "adaptive"))
        self.assertEqual(claims["prefix"], claims["midpoint"])
        self.assertEqual(claims["prefix"], claims["suffix"])
        self.assertLess(claims["straddle"], claims["prefix"])

    def test_cluster_driver_uses_two_large_sizes_and_reuses_all_verified_modes(self):
        effects = json.dumps({"tasks": [{"function": "run", "runs": "pool"}] * 4})
        with (patch.object(trial.tasks, "runner", return_value={}),
              patch.object(trial.tasks, "invoke", return_value=effects),
              patch.object(trial, "records", return_value=[b"mock\n"]) as records,
              patch.object(trial, "trial") as original,
              patch.object(trial, "sustained_trial", side_effect=lambda *a, **k: {}) as repeated):
            report = trial.collect(clusters=True)
        self.assertEqual(report["trial"], "cluster-position")
        self.assertEqual(set(report["sizes"]), {"16384", "65536"})
        self.assertCountEqual([c.args for c in records.call_args_list],
                              [(layout, rows) for layout in trial.CLUSTERS for rows in (16384, 65536)])
        self.assertEqual(repeated.call_count, 10)
        self.assertEqual(report["repeats"], 24)
        self.assertEqual(report["sizes"]["16384"]["suffix"]["claim_bytes"]["adaptive"], [5])
        original.assert_not_called()
        for other in ("--smoke", "--sustained"):
            with patch.object(trial.tasks, "hosted", return_value=True), redirect_stderr(io.StringIO()), \
                    patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
                trial.main(["--output", "ignored", "--summary", "ignored", "--clusters", other])
            collect.assert_not_called()

    def test_widths_preserve_byte_budget_and_repartition_the_same_objects(self):
        baseline = trial.records("midpoint")
        for width, length in ((128, 8176), (256, 4096), (512, 2056), (1024, 1036)):
            with self.subTest(width=width):
                block = trial.records("midpoint", width=width)
                if width == 256:
                    self.assertEqual(block, baseline)
                self.assertEqual(sum(map(len, block)), sum(map(len, baseline)))
                heavy = block[8192:8192 + width]
                self.assertEqual(len(json.loads(heavy[0])["message"]), length)
                split = trial.records("straddle", width=width)
                spread = trial.records("spread", width=width)
                self.assertCountEqual(split, block)
                self.assertCountEqual(spread, block)
                self.assertEqual(split[8192 - width // 2:8192 + width // 2], heavy)
                self.assertEqual(spread[::16384 // width], heavy)
                self.assertEqual(len([s for s in block if len(s) > 1024]), width)
                maxima = [max(trial.partition_sizes(lines, "adaptive")) for lines in (block, split, spread)]
                self.assertGreater(maxima[0], maxima[1])
                self.assertGreater(maxima[1], maxima[2])
        for layout, rows, width in (("uniform", 16384, 256), ("spread", 1024, 128), ("midpoint", 16384, 0)):
            with self.assertRaises(ValueError):
                trial.records(layout, rows, width=width)

    def test_width_driver_reuses_the_balanced_and_counted_trial(self):
        effects = json.dumps({"tasks": [{"function": "run", "runs": "pool"}] * 4})
        with (patch.object(trial.tasks, "runner", return_value={}),
              patch.object(trial.tasks, "invoke", return_value=effects),
              patch.object(trial, "records", return_value=[b"mock\n"] * trial.ROWS) as records,
              patch.object(trial, "sustained_trial", side_effect=lambda *a, **k: {}) as repeated):
            report = trial.collect(widths=True)
        self.assertEqual(report["trial"], "cluster-width")
        self.assertEqual(report["repeats"], 24)
        self.assertEqual(repeated.call_count, 12)
        self.assertEqual(list(report["sizes"]), ["16384"])
        self.assertEqual(records.call_args_list[0].args, ("uniform",))
        for request in records.call_args_list[1:]:
            layout, rows = request.args
            width = request.kwargs["width"]
            case = report["sizes"][str(rows)][f"{layout}-{width}"]
            self.assertEqual((case["long_rows"], case["layout"]), (width, layout))
            self.assertEqual(case["claim_bytes"]["cap-128"], [640] * 128)
        self.assertEqual(len(report["sizes"]["16384"]), 12)
        for flag in ("--clusters", "--smoke", "--sustained"):
            with patch.object(trial.tasks, "hosted", return_value=True), redirect_stderr(io.StringIO()), \
                    patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
                trial.main(["--output", "ignored", "--summary", "ignored", "--widths", flag])
            collect.assert_not_called()

    def test_cluster_width_budget_drift_stops_before_timing(self):
        effects = json.dumps({"tasks": [{"function": "run", "runs": "pool"}] * 4})
        for altered in ([b"xx"] * trial.ROWS, [b"xx"] * (trial.ROWS // 2)):
            with (patch.object(trial.tasks, "runner", return_value={}),
                  patch.object(trial.tasks, "invoke", return_value=effects),
                  patch.object(trial, "records", side_effect=[[b"x"] * trial.ROWS, altered]),
                  patch.object(trial, "sustained_trial") as repeated,
                  self.assertRaisesRegex(ValueError, "row or byte budget")):
                trial.collect(widths=True)
            repeated.assert_not_called()

    def test_rounds_balance_every_mode_and_policy(self):
        orders = list(trial.sustained_orders())
        self.assertEqual(len(orders), 24)
        self.assertEqual(len({(tuple(r["policies"]), tuple(r["modes"])) for r in orders}), 24)
        for key, names in (("policies", trial.CONTROLS), ("modes", trial.MODES)):
            for position in range(len(names)):
                self.assertEqual(Counter(order[key][position] for order in orders),
                                 {name: 24 // len(names) for name in names})
            adjacent = Counter((a, b) for order in orders for a, b in zip(order[key], order[key][1:]))
            self.assertEqual(adjacent, {(a, b): 24 // len(names) for a in names for b in names if a != b})

    def test_paired_controls_include_prep_and_amortize_process_time(self):
        lines = [b'{"id":2}\n'] * 16

        def invoke(binary, selector, source, deadline):
            if selector == "v":
                return b"16 144", 1
            serial = selector[0] == "s"
            prep = 0 if serial else (40 if selector[0].isupper() else 80)
            run = 100 if serial else 45
            rows = []
            wall = 400
            if selector.endswith("?"):
                rows.append("16 16 1 1 4 0")
                wall += 4
            for i in range(8 if selector.endswith("8") else 1):
                extra = 100 if i == 0 else 0
                rows.append(f"256 2176 16 {1 if serial else 16} {prep} {run + extra}")
                wall += prep + run + extra
            return "\n".join(rows).encode(), wall

        with patch.object(trial, "invoke", side_effect=invoke) as child:
            data = trial.sustained_trial(None, lines, None, 1)
        self.assertEqual(child.call_count, 305)
        self.assertEqual(data["cancelled_after_rows"], {"adaptive": 1, "cap-128": 1})
        row = data["modes"]["repeat_search"]["cap-128"]
        self.assertEqual(len(row["samples"]), 24)
        self.assertEqual(len(row["samples"][0]["batches"]), 8)
        self.assertEqual(row["median_ns"]["first_total_ns"], 185)
        self.assertEqual(row["median_ns"]["total_ns"], 85)
        self.assertEqual(row["median_ns"]["outside_ns"], 400)
        self.assertEqual(row["median_ns"]["wall_per_batch_ns"], (8 * 85 + 500) / 8)
        self.assertEqual(row["p95_total_ns"], 85)
        self.assertEqual(row["mad_total_ns"], 0)
        self.assertEqual(row["vs_scan"]["total_ns"], 125 / 85)
        self.assertEqual(row["vs_scan"]["total_wins"], 24)
        self.assertEqual(row["vs_serial"]["total_ns"], 100 / 85)
        self.assertEqual(row["vs_single"]["wall_per_batch_ns"], 585 / 147.5)
        report = {"runner": {"architecture": "test", "available_cpus": 4}, "repeats": 24,
                  "sizes": {"16": {"uniform": data}}}
        self.assertIn("1.471×", trial.summary(report))
        report["trial"] = "cluster-position"
        data["claim_bytes"] = {"adaptive": [42, 18], "cap-128": [20, 20, 20]}
        self.assertIn("| 16 | uniform | 42/20 | 1.000× | 1.000× | 0 |", trial.summary(report))
        report["trial"] = "cluster-width"
        text = trial.summary(report)
        self.assertIn("Single wall vs serial | Wall/batch vs serial", text)
        self.assertIn("Layout suffix counts long records", text)
        self.assertIn(f"| {600/585:.3f}× | {162.5/147.5:.3f}× | 1.000× |", text)

    def test_rejects_missing_extra_reordered_and_impossibly_timed_batches(self):
        valid = b"42 72 2 1 4 8\n"
        invalid = b"42 71 2 1 4 8\n"
        for output, wall in ((valid * 7, 100), (valid * 9, 200), (valid * 7 + invalid, 100), (valid * 8, 95)):
            with patch.object(trial, "invoke", return_value=(output, wall)), self.assertRaises(ValueError):
                trial.process_sample(None, None, 1, "adaptive", "repeat_search", (42, 72, 2, 1))

    def test_sizes_and_modes_reach_the_hosted_driver(self):
        effects = json.dumps({"tasks": [{"function": "run", "runs": "pool"}] * 4})
        for smoke in (True, False):
            with patch.object(trial.tasks, "runner", return_value={}), \
                    patch.object(trial.tasks, "invoke", return_value=effects), \
                    patch.object(trial, "records", return_value=[b"mock\n"]) as records, \
                    patch.object(trial, "trial") as original, patch.object(trial, "sustained_trial") as repeated:
                report = trial.collect(smoke=smoke, sustained=not smoke)
            self.assertEqual(set(report["sizes"]), {"1024", "16384", "65536"})
            self.assertCountEqual([c.args for c in records.call_args_list],
                                  [(layout, rows) for layout in trial.LAYOUTS for rows in trial.SIZES])
            self.assertEqual(repeated.call_count, 9)
            self.assertEqual(original.call_count, 3 if smoke else 0)
            self.assertEqual(report["repeats"], 0 if smoke else 24)
        with patch.object(trial.tasks, "hosted", return_value=True), redirect_stderr(io.StringIO()), \
                patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
            trial.main(["--output", "ignored", "--summary", "ignored", "--smoke", "--sustained"])
        collect.assert_not_called()
