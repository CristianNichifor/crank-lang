"""Small input and validation fixtures for the native watch benchmark."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_build_watch as bench
from tools.bench.benchmark_build_watch import ARMS, FORMAT, Snapshot, check_parity, compare_saves, edit_source
from tools.bench.benchmark_scalability import generate_workload


class BuildWatchBenchmarkTests(unittest.TestCase):
    def test_watch_comparison_checks_workload_and_parity(self):
        def report(delay):
            def sample(t):
                return dict(save_to_c_ms=1, save_to_published_ms=2, save_to_running_ms=t)
            rows = [{"edit": i, "order": list(ARMS if i % 2 else ARMS[::-1]),
                     "fresh": sample(t), "incremental": sample(t + delay)} for i, t in enumerate([20, 70, 10], 1)]
            return dict(format=FORMAT, samples=rows, source_lines=150, worker_modules=3, parity_comparisons=4)

        base, candidate = report(5), report(2)
        self.assertEqual(compare_saves(base, candidate), [("fresh", 20, 20), ("incremental", 25, 22)])
        for change in (dict(worker_modules=4), dict(source_lines=300), dict(parity_comparisons=3),
                       dict(samples=candidate["samples"][::-1])):
            with self.assertRaises(ValueError):
                compare_saves(base, candidate | change)

    def test_receipt_must_describe_all_real_inputs_and_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out"
            output.mkdir()
            source = root / "main.crk"
            runtime = root / "c_runtime.h"
            source.write_bytes(b"source")
            runtime.write_bytes(b"runtime")
            names = (*bench.ARTIFACTS, "module.ir.json", bench.host_target().program_name)
            for name in names:
                (output / name).write_bytes(name.encode())
            inputs = {"main.crk": bench.digest_file(source), "runtime:c_runtime.h": bench.digest_file(runtime)}
            facts = dict(format=bench.build_facts.FORMAT, compiler="fixture", compiler_sha256="0" * 64,
                         host="test", target="test", locked=False, lock_sha256=None, inputs=inputs,
                         outputs={name: bench.digest_file(output / name) for name in names})
            (output / "build.json").write_text(json.dumps(facts))
            self.assertEqual(bench.checked_facts(output, root, [runtime]), facts)
            for path in (source, runtime, output / "module.ir.json", output / names[-1]):
                with self.subTest(path=path):
                    saved = path.read_bytes()
                    path.write_bytes(b"changed")
                    with self.assertRaisesRegex(ValueError, path.name):
                        bench.checked_facts(output, root, [runtime])
                    path.write_bytes(saved)
            with self.assertRaisesRegex(ValueError, "c_runtime.h"):
                bench.checked_facts(output, root, [])

            # A concurrent export pins the slot implementation even if it
            # never allocates and no arena runtime was read in this round.
            slots = root / "c_arena_slots_runtime.h"
            slots.write_bytes(b"slots")
            with patch.object(bench.backend.runtime_files, "ROOT", root):
                with self.assertRaisesRegex(ValueError, slots.name):
                    bench.checked_facts(output, root, [runtime], c_exports=True)
                inputs["runtime:" + slots.name] = bench.digest_file(slots)
                (output / "build.json").write_text(json.dumps(facts))
                self.assertEqual(bench.checked_facts(output, root, [runtime], c_exports=True), facts)
                with self.assertRaisesRegex(ValueError, slots.name):
                    bench.checked_facts(output, root, [runtime])
                slots.write_bytes(b"edited")
                with self.assertRaisesRegex(ValueError, slots.name):
                    bench.checked_facts(output, root, [runtime], c_exports=True)

    def test_rejection_checks_diagnostics_publication_and_prior_program(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            receipt = output / ".native-cache" / "build.json"
            receipt.parent.mkdir()
            receipt.write_bytes(b"first")
            entry = output / "main.crk"
            arm = bench.Arm(entry, output, incremental=True, facts=True)
            arm.process = SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

            def reject(number, changed):
                self.assertEqual(changed, {str(entry)})
                arm.watch.publish(number, [], 1, 1, "", "error[E108]")

            with (patch.object(arm.watch, "round", side_effect=reject),
                  patch.object(bench.subprocess, "run", return_value=arm.process) as run):
                self.assertEqual(arm.reject(2, entry), (1, "", "error[E108]"))
                run.return_value = SimpleNamespace(returncode=0, stdout=b"wrong", stderr=b"")
                with self.assertRaisesRegex(ValueError, "runnable program"):
                    arm.reject(2, entry)

            def damaged(number, changed):
                receipt.write_bytes(b"replaced")
                reject(number, changed)

            with patch.object(arm.watch, "round", side_effect=damaged):
                with self.assertRaisesRegex(ValueError, "object receipt"):
                    arm.reject(2, entry)
            with patch.object(arm.watch, "round", side_effect=lambda *args: arm.watch.publish(
                    2, [], 1, 1, "", "error[E101]")):
                with self.assertRaisesRegex(ValueError, "argument-count"):
                    arm.reject(2, entry)

    def test_item_error_requires_current_position_and_selected_lowering_path(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            receipt = output / ".native-cache" / "build.json"
            receipt.parent.mkdir()
            receipt.write_bytes(b"first")
            leaf = output / "worker.crk"
            process = SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")
            for incremental in (False, True):
                with patch.object(bench, "captured") as capture:
                    arm = bench.Arm(leaf, output, incremental=incremental, check_items=True)
                    self.assertIn("--check-items", capture.call_args.args[1])
                arm.process = process
                error = f"{leaf.resolve()}:7:9: error[E821]"
                def reject(number, changed):
                    arm.watch.publish(number, [], 1, 1, "", error)
                with (patch.object(arm.watch, "round", side_effect=reject),
                      patch.object(bench.subprocess, "run", return_value=process)):
                    arm.watch.used_incremental = incremental
                    self.assertEqual(arm.reject(4, leaf, item_line=7), (1, "", error))
                    with self.assertRaisesRegex(ValueError, "documentation"):
                        arm.reject(4, leaf, item_line=8)
                    arm.watch.used_incremental = not incremental
                    with self.assertRaisesRegex(ValueError, "documentation"):
                        arm.reject(4, leaf, item_line=7)

    def test_edit_changes_only_one_worker_return(self):
        with tempfile.TemporaryDirectory() as directory:
            workload = generate_workload(Path(directory), lines=32, modules=2)
            original = workload.source.with_name("worker0.crk").read_text()
        edited = edit_source(original, 7)
        self.assertEqual(edited.replace("return total + 7", "return total"), original)
        self.assertNotEqual(edit_source(original, 8), edited)
        with self.assertRaisesRegex(ValueError, "one return"):
            edit_source("fn empty() {}\n", 7)

    def test_parity_rejects_bad_diagnostics_artifacts_and_execution(self):
        baseline = Snapshot({"unit worker": "unit"}, {"module.c": b"combined"}, (0, b"42\n", b""), "")
        check_parity(baseline, replace(baseline), b"42\n")
        for changed, error in (
            (replace(baseline, diagnostics="warning"), "diagnostics mismatch"),
            (replace(baseline, c_bundle={}), "c_bundle mismatch: unit worker"),
            (replace(baseline, artifacts={"module.c": b"other"}), "artifacts mismatch: module.c"),
            (replace(baseline, execution=(0, b"43\n", b"")), "incremental executable"),
            (replace(baseline, execution=(1, b"42\n", b"")), "incremental executable"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                check_parity(baseline, changed, b"42\n")


if __name__ == "__main__":
    unittest.main()
