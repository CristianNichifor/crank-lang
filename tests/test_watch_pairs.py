"""Interleaved watch scheduling, worker isolation and comparisons without compiling."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_build_watch as bench, watch_pairs as pairs


def example():
    def row(edit, profiled=False):
        result = {"edit": edit, "order": list(pairs.ARMS if edit % 2 else pairs.ARMS[::-1])}
        for arm in pairs.ARMS:
            result[arm] = dict(zip(pairs.CLOCKS, [10, 15, 20], strict=True))
            if profiled:
                result[arm]["save_to_running_ms"] = 900
                result[arm]["stages"] = {key: {"inclusive_ns": 2000000}
                                         for key in ("_link_reusing", "link_driver", "publish_cache", "install")}
        return result

    def worker(name):
        inputs = {f"{name}.crk": "d" * 64 for name in ("main", "generic", "worker0", "worker1", "worker2")}
        return dict(format=bench.FORMAT, inputs=inputs, flags=list(bench.FLAGS),
                    revision=("a" if name == "base" else "b") * 40,
                    source_lines=143, worker_modules=3, parity_comparisons=7,
                    samples=[row(i + 1) for i in range(6)], profiled_edit=row(7, True))

    return dict(format=pairs.FORMAT, commits=dict(base="a" * 40, candidate="b" * 40, control="b" * 40),
                harness_sha256="e" * 64, machine="x86_64", python="3.14", clang="clang 18",
                orders=pairs.orders(6), workers={name: worker(name) for name in pairs.NAMES})


class WatchPairTests(unittest.TestCase):
    def test_schedule_balances_positions_for_each_order_of_lowering(self):
        for size in (6, 12):
            schedule = pairs.orders(size)
            self.assertEqual(len(set(schedule)), 6)
            for phase in (0, 1):
                for position in range(3):
                    seen = [row[position] for row in schedule[phase::2]]
                    for name in pairs.NAMES:
                        self.assertEqual(seen.count(name), size // 6)
        for size in (-6, 0, 1, 7):
            with self.assertRaises(ValueError): pairs.orders(size)

    def test_publication_and_wall_are_paired_per_edit_without_the_profile(self):
        report = example()
        for row in report["workers"]["candidate"]["samples"]:
            row["fresh"]["save_to_published_ms"] = 18
            row["fresh"]["save_to_running_ms"] = 30
        summary = pairs.describe(json.loads(json.dumps(report)))
        self.assertIn("save_to_published_ms | 15.00 | 18.00 | 15.00 | 1.200", summary)
        self.assertIn("save_to_running_ms | 20.00 | 30.00 | 20.00 | 1.500 | 0.667–0.667", summary)
        self.assertIn("candidate | incremental | 2.00 | 2.00 | 2.00 | 2.00", summary)
        self.assertNotIn("900", summary)

    def test_mismatched_results_are_refused(self):
        for alter in (
            lambda r: r["commits"].update(control="a" * 40),
            lambda r: r["commits"].update(base="b" * 40),
            lambda r: r["orders"].reverse(),
            lambda r: r["workers"]["base"].update(parity_comparisons=0),
            lambda r: r["workers"]["candidate"]["inputs"].update(other="new"),
            lambda r: r["workers"]["candidate"]["samples"].pop(),
            lambda r: r["workers"]["candidate"]["samples"][0]["order"].reverse(),
            lambda r: r["workers"]["control"]["samples"][0]["fresh"].update(stages={}),
            lambda r: r["workers"]["control"]["samples"][0]["incremental"].update(save_to_c_ms=float("nan")),
            lambda r: r["workers"]["control"]["samples"][0]["fresh"].update(save_to_running_ms=11),
            lambda r: r["workers"]["control"]["profiled_edit"].update(edit=6),
        ):
            with self.subTest(alter=alter):
                report = example()
                alter(report)
                with self.assertRaises(ValueError): pairs.describe(report)

    def test_read_existing_artifact_without_a_compiler_run(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(pairs, "measure") as measure:
            path = Path(folder) / "watch-pairs.json"
            report = example()
            for version in (pairs.FORMAT, pairs.LEGACY):
                report["format"] = version
                if version == pairs.LEGACY:
                    for run in report["workers"].values():
                        del run["flags"], run["revision"]
                original = json.dumps(report)
                path.write_text(original, encoding="utf-8")
                with redirect_stdout(StringIO()) as output:
                    pairs.main(["--read", str(path)])
                self.assertEqual(path.read_text(encoding="utf-8"), original)
                self.assertIn("b" * 40, output.getvalue())
                self.assertIn("x86_64, Python 3.14, clang 18", output.getvalue())
                self.assertIn("unrecorded" if version == pairs.LEGACY else "--scalar", output.getvalue())
            report["commits"]["candidate"] = "a" * 40
            path.write_text(json.dumps(report), encoding="utf-8")
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                pairs.main(["--read", str(path)])
            measure.assert_not_called()

    def test_bad_revision_or_profile_identity_is_refused(self):
        for alter in (
            lambda r: r["commits"].update(candidate="", control=""),
            lambda r: r["commits"].update(base="z" * 40),
            lambda r: r["commits"].update(extra="c" * 40),
            lambda r: r["workers"].pop("control"),
            lambda r: r["workers"]["candidate"].pop("revision"),
            lambda r: r["workers"]["control"].update(revision="a" * 40),
            lambda r: r["commits"].update(candidate="d" * 40, control="d" * 40),
            lambda r: r.update(harness_sha256="1234"),
            lambda r: r.update(machine="  "),
            lambda r: r.pop("clang"),
            lambda r: r["workers"]["candidate"]["profiled_edit"]["fresh"]["stages"].pop("install"),
            lambda r: r["workers"]["control"]["profiled_edit"]["fresh"]["stages"]["install"].update(inclusive_ns=-1),
        ):
            report = example()
            alter(report)
            with self.subTest(alter=alter), self.assertRaises(ValueError):
                pairs.describe(report)

    def test_both_readers_reject_the_same_incomplete_or_unmatched_runs(self):
        for alter in (
            lambda w: w["inputs"].update({"worker2.crk": "e" * 64}),
            lambda w: w["inputs"].pop("worker1.crk"),
            lambda w: w["flags"].append("--release"),
            lambda w: w.pop("flags"),
            lambda w: w["samples"][0]["fresh"].update(save_to_c_ms=True),
            lambda w: w["samples"][0]["fresh"].pop("save_to_c_ms"),
            lambda w: w["samples"][1]["incremental"].update(save_to_published_ms=float("inf")),
            lambda w: w["samples"][1]["incremental"].update(save_to_running_ms="15"),
            lambda w: w["samples"][2].update(edit=2),
            lambda w: w["samples"][2]["order"].reverse(),
        ):
            report = example()
            base, candidate = [report["workers"][key] for key in ("base", "candidate")]
            alter(candidate)
            with self.subTest(alter=alter):
                with self.assertRaises(ValueError):
                    pairs.describe(report)
                with self.assertRaises(ValueError):
                    bench.compare_saves(base, candidate)

    def test_worker_out_of_step_stops_the_run(self):
        workers = {key: SimpleNamespace(stdin=StringIO()) for key in pairs.NAMES}
        with patch.object(pairs, "receive", return_value=2):
            with self.assertRaisesRegex(ValueError, "lost synchronization"):
                pairs.interleave(workers, pairs.orders(6))
        self.assertEqual(workers["candidate"].stdin.getvalue(), "")

    @unittest.skipUnless(sys.platform == "linux", "the watch trial uses Linux pipes")
    def test_real_worker_protocol_with_a_stub_driver_and_separate_folders(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp).resolve()
            driver = root / pairs.DRIVER
            driver.parent.mkdir(parents=True)
            driver.write_text('''from types import SimpleNamespace
backend = SimpleNamespace(__file__=__file__)

def benchmark(folder, *, samples, lines, modules, before_save):
    source = folder / "bench"
    source.mkdir(parents=True)
    (source / "main.crk").write_text("identical")
    for number in range(samples + 2):
        before_save(number)
    return {"folder": folder.name, "parameters": [samples, lines, modules]}
''')
            workers = {key: stack.enter_context(pairs.process(root, root / key, 6)) for key in pairs.NAMES}
            reports = pairs.interleave(workers, pairs.orders(6))
            for key, result in reports.items():
                self.assertEqual(result["folder"], key)
                self.assertEqual(result["parameters"], [6, 150, 3])
                self.assertEqual(result["inputs"], reports["candidate"]["inputs"])

    def test_workflow_has_an_explicit_opt_in(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/watch-editor-evidence.yml"
        text = path.read_text()
        self.assertIn("if: inputs.watch_pairs", text)
        self.assertIn("git merge-base --is-ancestor", text)
        self.assertIn("python tools/bench/watch_pairs.py", text)
